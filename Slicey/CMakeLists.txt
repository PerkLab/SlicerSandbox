#-----------------------------------------------------------------------------
set(MODULE_NAME Slicey)

#-----------------------------------------------------------------------------
set(MODULE_PYTHON_SCRIPTS
  ${MODULE_NAME}.py
  ${MODULE_NAME}Lib/__init__.py
  ${MODULE_NAME}Lib/Settings.py
  ${MODULE_NAME}Lib/FolderAccess.py
  ${MODULE_NAME}Lib/PythonExecutor.py
  ${MODULE_NAME}Lib/ClaudeClient.py
  ${MODULE_NAME}Lib/AgentBackends.py
  ${MODULE_NAME}Lib/ClaudeCodeAgent.py
  ${MODULE_NAME}Lib/ChatHistory.py
  ${MODULE_NAME}Lib/CodexAgent.py
  ${MODULE_NAME}Lib/RiskCheck.py
  ${MODULE_NAME}Lib/ServerRelay.py
  ${MODULE_NAME}Lib/Skills.py
  )

set(MODULE_PYTHON_RESOURCES
  Resources/Icons/${MODULE_NAME}.png
  Resources/UI/${MODULE_NAME}.ui
  )

#-----------------------------------------------------------------------------
slicerMacroBuildScriptedModule(
  NAME ${MODULE_NAME}
  SCRIPTS ${MODULE_PYTHON_SCRIPTS}
  RESOURCES ${MODULE_PYTHON_RESOURCES}
  WITH_GENERIC_TESTS
  )

#-----------------------------------------------------------------------------
if(BUILD_TESTING)

  # Register the unittest subclass in the main script as a ctest.
  # Note that the test will also be available at runtime.
  slicer_add_python_unittest(SCRIPT ${MODULE_NAME}.py)

  # Additional build-time testing
  add_subdirectory(Testing)
endif()
