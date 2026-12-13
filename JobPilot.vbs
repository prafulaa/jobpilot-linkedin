' JobPilot silent launcher: starts the supervisor (both dashboards +
' home page + daily schedule) if needed, then opens the home page.
' Resolves its directory and Python dynamically.
Dim sh, fso, root, http, ok, pyw
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)

ok = False
On Error Resume Next
Set http = CreateObject("MSXML2.XMLHTTP")
http.Open "GET", "http://127.0.0.1:8640/api/summary", False
http.Send
If Err.Number = 0 And http.Status = 200 Then ok = True
On Error GoTo 0

If Not ok Then
  If fso.FileExists("C:\Python314\pythonw.exe") Then
    pyw = "C:\Python314\pythonw.exe"
  Else
    pyw = "pythonw.exe"
  End If
  sh.Run """" & pyw & """ """ & root & "\supervisor.py""", 0, False
  WScript.Sleep 3500
End If
sh.Run "http://127.0.0.1:8640"
