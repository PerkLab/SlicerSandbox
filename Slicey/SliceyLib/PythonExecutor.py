import ast
import atexit
import base64
import builtins
import collections
import contextlib
import difflib
import io
import json
import logging
import os
import socket
import subprocess
import tempfile
import time
import traceback
import urllib.error
import urllib.request

import slicer

from . import Settings

logger = logging.getLogger(__name__)

# Boundary markers (character offsets into the console's text) recorded each time the user
# sends a new chat message - see markNewPrompt()/getPythonConsoleOutput().
_promptMarkers = collections.deque(maxlen=10)


def markNewPrompt():
    """Records a boundary at the console's current length, called once per user-sent chat
    message (SliceyLogic.sendUserMessage) so getPythonConsoleOutput() can scope its results to
    specific prompts."""
    text = _getConsoleText()
    if text is not None:
        _promptMarkers.append(len(text))


def _getConsoleText():
    """Returns the full text currently displayed in Slicer's Python console
    (slicer.app.pythonConsole()), or None if it can't be found. ctkPythonConsole has no public
    method to read back its displayed text - the text actually lives in its private QTextEdit-
    based implementation widget, so this reaches in via findChildren for the first child that
    responds to toPlainText(). Must be called from the main thread."""
    console = slicer.app.pythonConsole()
    if console is None:
        return None
    for child in console.findChildren("QWidget"):
        if hasattr(child, "toPlainText"):
            return child.toPlainText()
    return None


def getPythonConsoleOutput(historyIndex=0, offset=0, length=None):
    """Returns text printed to Slicer's Python console - including output from things other
    than the caller's own code, e.g. the user manually interacting with the GUI - scoped to a
    window between two chat-message boundaries. historyIndex=0 (default) is everything since
    the user's most recent chat message; 1 is the window one chat message before that; 2 two
    messages before that, etc. Up to 10 boundaries are kept. offset/length page through a long
    result (character-based, like Python slicing).
    """
    text = _getConsoleText()
    if text is None:
        return {"error": "Could not access Slicer's Python console widget."}

    maxHistoryIndex = len(_promptMarkers)
    if historyIndex < 0 or historyIndex > maxHistoryIndex:
        return {
            "error": (
                f"history_index must be between 0 and {maxHistoryIndex} "
                f"({maxHistoryIndex} prior chat message boundary/boundaries are known)."
            )
        }

    currentLength = len(text)
    if historyIndex == 0:
        start = _promptMarkers[-1] if _promptMarkers else 0
        end = currentLength
    else:
        end = _promptMarkers[-historyIndex]
        start = _promptMarkers[-historyIndex - 1] if historyIndex < maxHistoryIndex else 0

    start = max(0, min(start, currentLength))
    end = max(0, min(end, currentLength))
    segment = text[start:end]

    offset = max(0, offset)
    sliced = segment[offset:] if length is None else segment[offset:offset + max(0, length)]

    return {
        "text": sliced,
        "segmentLength": len(segment),
        "returnedLength": len(sliced),
        "historyIndex": historyIndex,
        "maxHistoryIndex": maxHistoryIndex,
    }


# Namespace shared by all the scripts of a conversation, so that variables, imports and functions
# defined by one run_python_in_slicer call are still there in the next one (as in the Python console).
# Models write follow-up scripts that way whether they are told or not; with a new namespace for
# each script they got a NameError and had to do the earlier steps again.
# None until the first script runs; dropped when a new chat starts or the scene is closed.
_persistentGlobals = None
_sceneCloseObserverAdded = False


def resetPersistentVariables():
    """Forgets the variables that earlier scripts defined. Called when a new chat starts and when
    the scene is closed (the variables would refer to nodes that no longer exist)."""
    global _persistentGlobals
    _persistentGlobals = None


def _getPersistentGlobals():
    global _persistentGlobals, _sceneCloseObserverAdded
    if not _sceneCloseObserverAdded:
        slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.StartCloseEvent, lambda caller, event: resetPersistentVariables())
        _sceneCloseObserverAdded = True
    if _persistentGlobals is None:
        import ctk
        import qt
        import vtk

        _persistentGlobals = {
            "slicer": slicer, "vtk": vtk, "qt": qt, "ctk": ctk,
            "getPythonConsoleOutput": getPythonConsoleOutput,
        }
        try:
            import numpy
            _persistentGlobals["numpy"] = numpy
        except ImportError:
            pass
    return _persistentGlobals


def _boundNames(tree):
    """Names that the script itself defines anywhere (assignment, import, def, class, loop variable...).
    Returns None if that cannot be told (star import, exec)."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.Name) and node.id in ("exec", "eval", "globals", "locals"):
            return None
        elif hasattr(ast, "MatchAs") and isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif hasattr(ast, "MatchMapping") and isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _suggest(name, candidates):
    close = difflib.get_close_matches(name, [c for c in candidates if not c.startswith("_")], n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(close)}?" if close else ""


def _guardedNodes(tree):
    """Nodes inside try blocks or under an if: the script handles a missing name there itself."""
    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Try, ast.If, ast.IfExp)) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
            for child in ast.walk(node):
                guarded.add(id(child))
    return guarded


def _apiPreCheck(tree, execGlobals):
    """API pre-check. Finds errors that can be told without running the script: names that are defined nowhere, and
    attributes that do not exist on the slicer and vtk modules, on slicer.util, slicer.modules,
    slicer.app, slicer.mrmlScene and on the classes in them. Returns a list of messages."""
    problems = []
    guarded = _guardedNodes(tree)
    bound = _boundNames(tree)
    if bound is not None:
        reported = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and id(node) not in guarded
                    and node.id not in bound and node.id not in execGlobals and not hasattr(builtins, node.id)
                    and node.id not in reported):
                reported.add(node.id)
                problems.append(f"line {node.lineno}: name '{node.id}' is not defined."
                                + _suggest(node.id, list(bound) + list(execGlobals)))
    else:
        bound = set()

    # attribute chains that start at a module which the script does not redefine
    roots = {name: execGlobals[name] for name in ("slicer", "vtk", "qt", "ctk")
             if name in execGlobals and name not in bound}
    import types
    walkable = (types.ModuleType, type)
    singletons = [getattr(slicer, name, None) for name in ("util", "modules", "app", "mrmlScene")]
    children = set()
    definedPaths = set()  # dotted names that the script assigns (slicer.myCache = ...) or imports (import vtk.util.colors)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            children.add(id(node.value))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            try:
                definedPaths.add(ast.unparse(node))
            except Exception:
                pass
        elif isinstance(node, ast.Import):
            definedPaths.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            definedPaths.update(f"{node.module}.{alias.name}" for alias in node.names)
            definedPaths.add(node.module)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or id(node) in children or id(node) in guarded:
            continue
        chain = []
        current = node
        while isinstance(current, ast.Attribute):
            chain.append(current)
            current = current.value
        if not isinstance(current, ast.Name) or current.id not in roots:
            continue
        chain.reverse()
        obj = roots[current.id]
        path = current.id
        for attribute in chain:
            if not (isinstance(obj, walkable) or any(obj is s for s in singletons if s is not None)):
                break
            if isinstance(attribute.ctx, (ast.Store, ast.Del)):
                break
            name = attribute.attr
            candidate = f"{path}.{name}"
            if any(defined == candidate or defined.startswith(candidate + ".") for defined in definedPaths):
                break  # the script makes this name itself
            if obj is getattr(slicer, "modules", None) and name[:1].isupper():
                break  # slicer.modules.XxxWidget / XxxInstance appear when a module is opened
            try:
                nextObj = getattr(obj, name)
            except AttributeError:
                problems.append(f"line {attribute.lineno}: {path} has no attribute '{name}'." + _suggest(name, dir(obj)))
                break
            except Exception:
                break
            obj = nextObj
            path += "." + name
    return problems


def _nodeVariables(execGlobals, nodes):
    """'name = node name (class)' for the given nodes that a variable of the scripts refers to."""
    described = []
    for node in nodes:
        names = [name for name, value in execGlobals.items() if value is node and not name.startswith("_")]
        label = f"'{node.GetName()}' ({node.GetClassName().replace('vtkMRML', '').replace('Node', '')})"
        described.append(f"{names[0]} = {label}" if names else label)
    return described


def _stepwiseFailureNote(statements, failedIndex, execGlobals, addedNodes):
    """What the model is told after statement `failedIndex` of a script raised an exception."""
    failed = statements[failedIndex]
    lastLine = getattr(failed, "end_lineno", failed.lineno)
    failedLines = f"line {failed.lineno}" if lastLine == failed.lineno else f"lines {failed.lineno}-{lastLine}"
    note = "\n"
    if failedIndex == 0:
        note += f"The error is in the first statement ({failedLines}); nothing after it was run."
    else:
        ranLines = "Line 1" if failed.lineno == 2 else f"Lines 1-{failed.lineno - 1}"
        note += (f"{ranLines} of this script ran successfully: what they did is in the scene now "
                 f"and their variables are defined. The statement at {failedLines} failed and nothing after it was run.")
    if isinstance(failed, (ast.For, ast.While, ast.With, ast.Try, ast.If)):
        note += " That statement is a block, so the part of it before the error did run."
    scene = slicer.mrmlScene
    kept = [node for node in addedNodes if scene.IsNodePresent(node) and not node.GetHideFromEditors()
            and not node.GetSingletonTag() and not node.IsA("vtkMRMLDisplayNode") and not node.IsA("vtkMRMLStorageNode")]
    if kept:
        described = _nodeVariables(execGlobals, kept)
        more = f" and {len(described) - 12} more" if len(described) > 12 else ""
        note += f" Already made by this script, do NOT load or create them again: {', '.join(described[:12])}{more}."
    firstFailedLine = failed.lineno
    if failedIndex == 0:
        note += " Fix the error and send the script again" + (", without creating those again." if kept else ".")
    else:
        note += (f" Now send ONLY the corrected code from line {firstFailedLine} on. "
                 f"Do not send {ranLines[0].lower() + ranLines[1:]} again, or it would be done a second time.")
    return note


def _executeStepwise(code, execGlobals, addedNodes, apiPreCheck=True):
    """Stepwise execution: runs `code` one top-level statement at a time in `execGlobals`, after the
    API pre-check if `apiPreCheck`. Returns None on success, or the error text, which tells which
    lines ran so that only the rest has to be sent again."""
    try:
        tree = ast.parse(code, "<string>")
    except SyntaxError:
        return traceback.format_exc(limit=0) + "\nNothing was run. Fix the syntax error and send the script again."
    try:
        problems = _apiPreCheck(tree, execGlobals) if apiPreCheck else []
    except Exception:
        logger.warning("Slicey: could not check a script before running it", exc_info=True)
        problems = []
    if problems:
        return ("The script was checked before running and was NOT run, nothing has changed:\n- "
                + "\n- ".join(problems[:8]) + "\nFix this and send the script again.")
    for index, statement in enumerate(tree.body):
        module = ast.Module(body=[statement], type_ignores=[])
        try:
            exec(compile(module, "<string>", "exec"), execGlobals)
        except Exception as exception:
            # without the frame of this function, so that the traceback starts at the script
            error = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__.tb_next))
            try:
                error += _stepwiseFailureNote(tree.body, index, execGlobals, addedNodes)
            except Exception:
                logger.warning("Slicey: could not describe a failed script", exc_info=True)
            return error
    return None


def executeInProcess(code, stepwise=None, apiPreCheck=None):
    """Executes `code` directly inside this already-running Slicer process. Must be called
    from the main thread (touches slicer/vtk/qt/ctk).

    Variables defined by the code stay available to the code of later calls, see
    resetPersistentVariables().

    stepwise: run the code one top-level statement at a time, so that after an error what already
    ran is kept and reported, see _executeStepwise(). apiPreCheck: before that, reject code that
    uses names that do not exist, see _apiPreCheck(). None: as the settings say (on for local models).
    """
    import vtk

    if stepwise is None:
        stepwise = Settings.getStepwiseExecution()
    if apiPreCheck is None:
        apiPreCheck = Settings.getApiPreCheck()
    execGlobals = _getPersistentGlobals()
    execGlobals.pop("__execResult", None)  # of an earlier call

    addedNodes = []
    observerTag = None
    if stepwise:
        # the nodes that the code adds, to tell them to the model if a later statement fails
        @vtk.calldata_type(vtk.VTK_OBJECT)
        def onNodeAdded(caller, event, node):
            addedNodes.append(node)

        observerTag = slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.NodeAddedEvent, onNodeAdded)

    stdoutBuf = io.StringIO()
    stderrBuf = io.StringIO()
    error = None
    try:
        with contextlib.redirect_stdout(stdoutBuf), contextlib.redirect_stderr(stderrBuf):
            if stepwise:
                error = _executeStepwise(code, execGlobals, addedNodes, apiPreCheck)
            else:
                exec(code, execGlobals)
    except Exception:
        error = traceback.format_exc()
    finally:
        if observerTag is not None:
            slicer.mrmlScene.RemoveObserver(observerTag)
    result = execGlobals.get("__execResult") if error is None else None
    return {
        "stdout": stdoutBuf.getvalue(),
        "stderr": stderrBuf.getvalue(),
        "success": error is None,
        "error": error,
        "result": result if isinstance(result, dict) else None,
    }


def _wrapCodeForRemoteCapture(code):
    """Returns Python source text that, when exec'd by WebServer's /slicer/exec handler,
    runs `code` while capturing stdout/stderr into the __execResult dict the handler already
    returns as JSON. The user code is embedded as base64 so no escaping/quoting concerns
    arise regardless of its content.
    """
    encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
    return (
        "import base64, io, contextlib, traceback\n"
        f"__slicey_code = base64.b64decode({encoded!r}).decode('utf-8')\n"
        "__slicey_stdout = io.StringIO()\n"
        "__slicey_stderr = io.StringIO()\n"
        "__slicey_globals = globals()\n"
        "try:\n"
        "    with contextlib.redirect_stdout(__slicey_stdout), contextlib.redirect_stderr(__slicey_stderr):\n"
        "        exec(__slicey_code, __slicey_globals)\n"
        "    __slicey_result = __slicey_globals.get('__execResult')\n"
        "    __execResult = {\n"
        "        'stdout': __slicey_stdout.getvalue(),\n"
        "        'stderr': __slicey_stderr.getvalue(),\n"
        "        'success': True,\n"
        "        'error': None,\n"
        "        'result': __slicey_result if isinstance(__slicey_result, dict) else None,\n"
        "    }\n"
        "except Exception:\n"
        "    __execResult = {\n"
        "        'stdout': __slicey_stdout.getvalue(),\n"
        "        'stderr': __slicey_stderr.getvalue(),\n"
        "        'success': False,\n"
        "        'error': traceback.format_exc(),\n"
        "        'result': None,\n"
        "    }\n"
    )


class _CompanionInstance:
    def __init__(self):
        self.process = None
        self.port = None

    def isRunning(self):
        return self.process is not None and self.process.poll() is None

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            except Exception:
                logger.warning("Slicey: error stopping companion Slicer instance", exc_info=True)
        self.process = None
        self.port = None


_companion = _CompanionInstance()
atexit.register(_companion.stop)


def _findFreePort():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _writeStartupScript(port):
    script = (
        "widget = slicer.modules.webserver.widgetRepresentation().self()\n"
        "widget.enableSlicerHandler.checked = True\n"
        "widget.enableSlicerHandlerExec.checked = True\n"
        f"widget.logic.port = {port}\n"
        "widget.startServer()\n"
    )
    fd, path = tempfile.mkstemp(prefix="SliceyWebServerStartup_", suffix=".py")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(script)
    return path


def _isServerReady(port, timeoutSeconds):
    deadline = time.time() + timeoutSeconds
    url = f"http://localhost:{port}/slicer/system/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def companionInstanceRunning():
    return _companion.isRunning()


def stopCompanionInstance():
    _companion.stop()


def ensureCompanionInstance(timeoutSeconds=60):
    """Launches (if not already running) a companion Slicer process with the WebServer exec
    API enabled, and waits until it responds. Safe to call from a background thread (only
    touches subprocess/socket/urllib, not Slicer/Qt objects). Returns the port number.
    """
    if _companion.isRunning() and _isServerReady(_companion.port, timeoutSeconds=1):
        return _companion.port

    _companion.stop()
    port = _findFreePort()
    scriptPath = _writeStartupScript(port)
    exePath = slicer.app.applicationFilePath()
    process = subprocess.Popen([exePath, "--python-script", scriptPath, "--no-splash"])
    _companion.process = process
    _companion.port = port

    if not _isServerReady(port, timeoutSeconds=timeoutSeconds):
        _companion.stop()
        raise RuntimeError(f"Timed out waiting for the companion Slicer instance's web server to start on port {port}")

    return port


def executeInNewInstance(code, timeoutSeconds=120):
    """Runs `code` in a companion Slicer instance over its WebServer exec API. Safe to call
    from a background thread.
    """
    try:
        port = ensureCompanionInstance()
    except Exception as e:
        return {"stdout": "", "stderr": "", "success": False, "error": str(e), "result": None}

    wrapped = _wrapCodeForRemoteCapture(code)
    url = f"http://localhost:{port}/slicer/exec"
    request = urllib.request.Request(url, data=wrapped.encode("utf-8"), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeoutSeconds) as response:
            body = response.read().decode("utf-8")
    except urllib.error.URLError as e:
        return {"stdout": "", "stderr": "", "success": False, "error": f"Could not reach companion Slicer instance: {e}", "result": None}

    try:
        result = json.loads(body)
    except json.JSONDecodeError:
        return {"stdout": "", "stderr": body, "success": False, "error": "Companion instance returned a non-JSON response", "result": None}
    return result
