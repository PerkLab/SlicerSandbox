import atexit
import base64
import collections
import contextlib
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


def executeInProcess(code):
    """Executes `code` directly inside this already-running Slicer process. Must be called
    from the main thread (touches slicer/vtk/qt/ctk).

    Variables defined by the code stay available to the code of later calls, see
    resetPersistentVariables().
    """
    execGlobals = _getPersistentGlobals()
    execGlobals.pop("__execResult", None)  # of an earlier call

    stdoutBuf = io.StringIO()
    stderrBuf = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdoutBuf), contextlib.redirect_stderr(stderrBuf):
            exec(code, execGlobals)
        result = execGlobals.get("__execResult")
        return {
            "stdout": stdoutBuf.getvalue(),
            "stderr": stderrBuf.getvalue(),
            "success": True,
            "error": None,
            "result": result if isinstance(result, dict) else None,
        }
    except Exception:
        return {
            "stdout": stdoutBuf.getvalue(),
            "stderr": stderrBuf.getvalue(),
            "success": False,
            "error": traceback.format_exc(),
            "result": None,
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
