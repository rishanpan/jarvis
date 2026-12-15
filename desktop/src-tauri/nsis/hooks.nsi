; Installer hooks for Jarvis.
;
; The 7.0.x upgrade left the user staring at the OLD process: the new installer
; finished, single-instance forwarded the launch to the copy still running, and
; the old tray icon stayed. So before anything is written, close every running
; copy and clear the leftovers that make a second icon or a second autostart.

!macro NSIS_HOOK_PREINSTALL
  DetailPrint "Closing running Jarvis processes..."
  nsExec::Exec 'taskkill /F /IM Jarvis.exe /T'
  Pop $0
  Sleep 1500
  ; Belt and braces: the old 7.0.x builds may have registered under these names.
  nsExec::Exec 'taskkill /F /IM jarvis.exe /T'
  Pop $0

  DetailPrint "Removing old autostart entries..."
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Jarvis"
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "jarvis"
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Jarvis (Desktop)"

  ; Old per-user installs that are not this $INSTDIR. The app's own data lives
  ; in %LOCALAPPDATA%\nl.rishanpancham.jarvis and is deliberately NOT touched.
  RMDir /r "$LOCALAPPDATA\Programs\Jarvis"
  RMDir /r "$LOCALAPPDATA\Jarvis\resources"
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  nsExec::Exec 'taskkill /F /IM Jarvis.exe /T'
  Pop $0
  Sleep 1000
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "Jarvis"
!macroend
