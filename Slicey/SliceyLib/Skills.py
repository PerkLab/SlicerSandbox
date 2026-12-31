"""Skills: tested recipes for Slicer tasks, in the Agent Skills layout.

A skill set is a folder with one folder per skill, <skill name>/SKILL.md. The file starts with
a header between two --- lines (name, description, and under metadata: a category and
always: "true" for a skill that goes into every prompt), followed by the recipe text.

How the skills reach the model depends on the backend (see deliveryMode):
- "native": Claude Code gets the skill sets as its own skills. It sees the name and description
  of each and loads the ones it needs. Only the skills marked "always" are put into the prompt.
- "prompt": for each request the skills that match it best are put into the system prompt in
  whole, and the next best ones are listed so that the model can open them with read_text_file.
  Small local models need this: they rarely open a skill themselves.

A skill source is a {"path": str, "enabled": bool, "url": str} dict stored in the application
settings: a folder of the user's own, or a skill set installed from the URL of a zip file
(see installFromUrl), which can be updated from that URL again.
"""

import io
import json
import logging
import math
import re
import shutil
import tempfile
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

import slicer

from . import Settings

logger = logging.getLogger(__name__)

STOP_WORDS = {"the", "a", "an", "and", "or", "to", "of", "in", "as", "it", "its", "is", "for", "with", "on", "at",
              "by", "from", "this", "that", "use", "when"}
K1 = 1.5  # repeats of a word add less and less
B = 0.75  # long skills are scaled down
MAX_RANK = 3  # only the best matches up to this rank are put into the prompt in whole
INDEX_SIZE = 12  # how many of the other skills are listed for the model to open
MAX_DOWNLOAD_BYTES = 20000000  # a skill set is text; a larger download is something else
MAX_SKILL_BYTES = 200000
MAX_SKILL_SET_FILES = 5000
SKILL_FILE = "SKILL.md"
PLUGIN_NAME = "slicey"  # Claude Code names a skill of the plugin slicey:<skill name>
SHORT_FOLLOW_UP_WORDS = 5  # a shorter message ("yes", "try again") keeps the skills of the request before it

_promptText = ""  # the skills part of the system prompt for the current request
_given = []  # names of the skills that are in it in whole


def getSources():
    """The skill folders, a list of {"path", "enabled", "url"} dicts. "url" is where the folder
    was installed from, empty for a folder of the user's own."""
    sources = Settings.getJson("SkillSources", [])
    return [{"path": s.get("path", ""), "enabled": bool(s.get("enabled", True)), "url": s.get("url", "")}
            for s in sources if s.get("path")]


def setSources(sources):
    Settings.setJson("SkillSources", sources)


def addSource(path, enabled=True, url=""):
    """Adds a folder to the list, or updates its entry if it is already there."""
    resolved = str(Path(path).expanduser().resolve())
    sources = getSources()
    for source in sources:
        if source["path"] == resolved:
            source["url"] = url or source["url"]
            break
    else:
        sources.append({"path": resolved, "enabled": enabled, "url": url})
    setSources(sources)


def setSourceEnabled(path, enabled):
    sources = getSources()
    for source in sources:
        if source["path"] == path:
            source["enabled"] = enabled
    setSources(sources)


def removeSource(path):
    """Takes a folder off the list. A folder that was installed from a URL is erased as well;
    a folder of the user's own is left as it is."""
    for source in getSources():
        if source["path"] == path and source["url"] and _isInstalledFolder(path):
            shutil.rmtree(path, ignore_errors=True)
    setSources([s for s in getSources() if s["path"] != path])


def activeFolders():
    """Folders that skills are read from, in the order listed. A skill in a later folder
    replaces a skill of the same name in an earlier one."""
    return [s["path"] for s in getSources() if s["enabled"] and Path(s["path"]).is_dir()]


def installRoot():
    """Folder that skill sets downloaded from a URL are installed into."""
    return Path(slicer.app.slicerUserSettingsFilePath).parent / "SliceySkills"


def _isInstalledFolder(path):
    try:
        return Path(path).resolve().parent == installRoot().resolve()
    except OSError:
        return False


def installFromUrl(url):
    """Downloads a zip file of skills (<skill name>/SKILL.md) and installs it into its own folder under
    installRoot(). A skill set that was installed from the same URL before is replaced, which
    is how it is updated. Returns (folder, number of skills). Raises ValueError with a message
    for the user if the download is not a usable skill set."""
    url = url.strip()
    scheme = urllib.parse.urlparse(url).scheme
    if scheme not in ("http", "https"):
        raise ValueError("The address must start with https:// or http://")

    existing = next((s for s in getSources() if s["url"] == url and _isInstalledFolder(s["path"])), None)
    if existing:
        folder = Path(existing["path"])
    else:
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(urllib.parse.urlparse(url).path).stem).strip("-.") or "skills"
        folder = installRoot() / name
        number = 2
        while folder.exists():
            folder = installRoot() / f"{name}-{number}"
            number += 1

    request = urllib.request.Request(url, headers={"User-Agent": "Slicey"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except Exception as e:
        raise ValueError(f"Could not download {url}: {e}")
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"The file is larger than {MAX_DOWNLOAD_BYTES // 1000000} MB, which is too large for a skill set.")

    # A skill is a folder of the archive that has a SKILL.md file. Each is installed as
    # <skill name>/<its files>; a file path that could lead out of that folder is left out.
    files = {}  # (skill name, path inside the skill folder as a tuple) -> bytes
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = {tuple(p for p in info.filename.replace("\\", "/").split("/") if p): info
                       for info in archive.infolist() if not info.is_dir()}
            skillRoots = sorted(parts[:-1] for parts in entries if parts[-1] == SKILL_FILE and len(parts) >= 2)
            for root in skillRoots:
                name = root[-1]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
                    continue
                try:
                    parseSkill(Path(name) / SKILL_FILE, archive.read(entries[root + (SKILL_FILE,)]).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                for parts, info in entries.items():
                    inside = parts[len(root):]
                    if parts[:len(root)] != root or not inside or info.file_size > MAX_SKILL_BYTES:
                        continue
                    if any(p in (".", "..") or ":" in p for p in inside):
                        continue
                    if len(files) >= MAX_SKILL_SET_FILES:
                        raise ValueError("The zip file has too many files for a skill set.")
                    files[(name, inside)] = archive.read(info)
    except zipfile.BadZipFile:
        raise ValueError("The download is not a zip file. Give the address of a .zip file of skills "
                         f"(a folder for each skill, with a {SKILL_FILE} file in it).")
    count = len({name for name, _ in files})
    if not count:
        raise ValueError(f"The zip file contains no skills (a folder for each skill, with a {SKILL_FILE} file in it).")

    installRoot().mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="installing-", dir=installRoot()))
    try:
        for (name, inside), content in files.items():
            target = temporary.joinpath(name, *inside)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if folder.exists():
            shutil.rmtree(folder)
        temporary.rename(folder)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    addSource(str(folder), url=url)
    return str(folder), count


def _skillFiles(folder):
    try:
        return sorted(p for p in Path(folder).glob(f"*/{SKILL_FILE}") if p.is_file())
    except OSError:
        return []


def countSkills(folder):
    return len(_skillFiles(folder))


def _headerValue(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            return str(json.loads(text))
        except ValueError:
            return text[1:-1]
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def parseSkill(path, text):
    """Reads a SKILL.md file. The header is the small part of YAML that skill files use:
    "key: value" lines, a value in quotes, a value on indented following lines after > or |,
    and one level of indented keys (metadata), which are read like the other keys."""
    parts = text.split("---", maxsplit=2)
    if parts[0].strip() != "" or len(parts) < 3:
        raise ValueError("missing or misplaced --- header")
    skill = {}
    blockKey = None  # key whose value is on the following indented lines
    for line in parts[1].splitlines():
        if line.strip() == "" or line.strip().startswith("#"):
            continue
        indented = line[0] in " \t"
        if blockKey and indented:
            skill[blockKey] = (skill[blockKey] + " " + line.strip()).strip()
            continue
        blockKey = None
        if ":" not in line:
            raise ValueError(f"header line without ':': {line}")
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            blockKey = key
            skill[key] = ""
        elif value != "" or indented:
            skill[key] = _headerValue(value)
    path = Path(path)
    skill["name"] = path.parent.name  # the folder name is the skill's name
    skill.setdefault("description", "")
    skill.setdefault("category", "other")
    skill["path"] = str(path)
    skill["body"] = parts[2].strip()
    return skill


def loadSkills(folders=None):
    """Returns {name: skill} read from the folders (the active ones by default). A file that
    cannot be read as a skill is skipped with a warning."""
    skills = {}
    for folder in (activeFolders() if folders is None else folders):
        for path in _skillFiles(folder):
            try:
                skills[path.parent.name] = parseSkill(path, path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                logger.warning(f"Slicey: skipped skill file {path}: {e}")
    return skills


def isAlways(skill):
    return str(skill.get("always", "")).lower() == "true"


def deliveryMode(backend=None):
    """"native" if the backend gets the skills as its own skills, else "prompt". The
    SkillsDelivery setting ("auto", "native" or "prompt") can force one; "auto" is native for
    Claude Code with a Claude model."""
    backend = backend or Settings.getBackend()
    setting = Settings.getString("SkillsDelivery", "auto")
    if setting == "prompt" or backend not in ("claude", "server"):
        return "prompt"
    if setting == "native":
        return "native"
    return "native" if backend == "claude" else "prompt"


def writePlugin(folder):
    """Writes the active skills as a Claude Code plugin into folder (replacing it) and returns
    the folder, or None if there are no skills to pass on. Skills marked "always" are left
    out: they are in the system prompt already."""
    skills = {name: s for name, s in loadSkills().items() if not isAlways(s)}
    folder = Path(folder)
    if folder.exists():
        shutil.rmtree(folder)
    if not skills:
        return None
    (folder / ".claude-plugin").mkdir(parents=True)
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": PLUGIN_NAME, "version": "1.0.0",
        "description": "Recipes for working in 3D Slicer, from the skill sets chosen in Slicey's settings"}),
        encoding="utf-8")
    for name, skill in skills.items():
        shutil.copytree(Path(skill["path"]).parent, folder / "skills" / name)
    return str(folder)


def _stem(word):
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _tokenize(text):
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP_WORDS]


def _skillText(skill):
    # the description counts three times, so that it weighs more than the body
    return "\n".join([re.sub(r"[-_]", " ", skill["name"])] + [skill["description"]] * 3 + [skill["body"]])


def scores(skills, request):
    """BM25 score of each skill for the request, as {name: score}."""
    words = {name: _tokenize(_skillText(s)) for name, s in skills.items()}
    count = len(words)
    averageLength = sum(len(w) for w in words.values()) / count
    documentFrequency = Counter()
    for w in words.values():
        documentFrequency.update(set(w))
    query = set(_tokenize(request))
    result = {}
    for name, w in words.items():
        frequency = Counter(w)
        score = 0.0
        for word in query:
            if frequency[word] == 0:
                continue
            idf = math.log((count - documentFrequency[word] + 0.5) / (documentFrequency[word] + 0.5) + 1)
            score += idf * frequency[word] * (K1 + 1) / (frequency[word] + K1 * (1 - B + B * len(w) / averageLength))
        result[name] = score
    return result


def _render(skill):
    return f"## {skill['name']}\n{skill['description']}\n\n{skill['body']}"


def _renderIndex(skills, anyChosen):
    folders = sorted({str(Path(s["path"]).parent.parent) for s in skills.values()})
    where = folders[0] if len(folders) == 1 else None
    location = f"{where}/<name>/{SKILL_FILE}" if where else "the file path is given with each"
    if anyChosen:
        lines = [f"The skills above were chosen for this task: follow them first. Only if a step of the task is "
                 f"not covered by them, use read_text_file to open one of these other skills ({location}) "
                 f"before writing code for that step. They are text files to read, not Python modules to import."]
    else:
        lines = [f"More skills for working in 3D Slicer are files. Before your first run_python_in_slicer call, "
                 f"use read_text_file to open each skill below that matches a step of the task ({location}). "
                 f"They are text files to read, not Python modules to import. They contain tested code; Slicer "
                 f"function names written from memory are often wrong."]
    groups = {}
    for skill in skills.values():
        groups.setdefault(skill["category"], []).append(skill)
    for category in sorted(groups):
        lines.append(f"\n## {category}")
        for skill in sorted(groups[category], key=lambda s: s["name"]):
            path = "" if where else f" ({skill['path']})"
            lines.append(f"- {skill['name']}{path}: {skill['description']}")
    return "\n".join(lines)


def buildPrompt(skills, request, budget):
    """Returns (text for the system prompt, names of the skills that are in it in whole).
    budget is the most characters the whole skills may take."""
    if not skills:
        return "", []
    always = [name for name, s in skills.items() if isAlways(s)]
    chosen = list(always)
    used = sum(len(_render(skills[name])) + 2 for name in chosen)
    score = scores(skills, request)
    ranked = [name for name in sorted(score, key=score.get, reverse=True) if name not in chosen]
    for name in ranked[:MAX_RANK]:
        size = len(_render(skills[name])) + 2
        if used + size <= budget:
            chosen.append(name)
            used += size
    parts = []
    if chosen:
        parts.append("Skills for working in 3D Slicer. Use the ones that fit the task.")
        parts += [_render(skills[name]) for name in chosen]
    rest = [name for name in ranked if name not in chosen][:INDEX_SIZE]
    if rest:
        parts.append(_renderIndex({name: skills[name] for name in rest}, len(chosen) > len(always)))
    return "\n\n".join(parts), chosen


def nativePromptText(skills):
    """The skills part of the system prompt when the backend has the skills natively: the
    skills marked "always" in whole, and a line on how to use the others."""
    always = [s for s in skills.values() if isAlways(s)]
    parts = [_render(s) for s in always]
    if len(skills) > len(always):
        parts.append(f"Tested recipes for Slicer tasks are available to you as skills (their names start with "
                     f"{PLUGIN_NAME}:). Before your first run_python_in_slicer call, load each skill that matches a "
                     f"step of the task with the Skill tool and follow it. Slicer function names written from "
                     f"memory are often wrong.")
    return "\n\n".join(parts), [s["name"] for s in always]


def selectForRequest(request):
    """Chooses the skills for a new user message and keeps them for the system prompt."""
    global _promptText, _given
    try:
        skills = loadSkills()
        if not skills:
            _promptText, _given = "", []
            return
        if deliveryMode() == "native":
            _promptText, _given = nativePromptText(skills)
            return
        if _promptText and len(request.split()) < SHORT_FOLLOW_UP_WORDS:
            return
        budget = int(Settings.getString("SkillsBudget", "12000"))
        _promptText, _given = buildPrompt(skills, request, budget)
        logger.info("Slicey skills for this request: " + ", ".join(_given))
    except Exception:
        logger.exception("Slicey: could not choose skills")
        _promptText, _given = "", []


def promptText():
    return _promptText


def givenSkills():
    return list(_given)
