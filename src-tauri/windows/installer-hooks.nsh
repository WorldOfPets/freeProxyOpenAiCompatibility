!macro NSIS_HOOK_PREUNINSTALL
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$INSTDIR\delete-app-data.ps1" -DataDir "$LOCALAPPDATA\FreeProxyAPI\data"'
    Pop $0
    Pop $1
    ${If} $0 != 0
      DetailPrint "delete-app-data failed: $1"
      ${If} ${Silent}
        !insertmacro WriteErrorToConsole "Could not delete application data: $1$\r$\n"
      ${EndIf}
      ${IfNot} ${Silent}
      ${AndIf} $PassiveMode <> 1
        MessageBox MB_ICONSTOP "Could not delete application data. $1"
      ${EndIf}
      SetErrorLevel 2
      Abort
    ${EndIf}
  ${EndIf}
!macroend
