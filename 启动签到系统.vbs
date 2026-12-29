' 无窗口启动器：静默运行同目录下的签到系统 exe
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
ws.CurrentDirectory = base
For Each f In fso.GetFolder(base).Files
    If LCase(fso.GetExtensionName(f.Name)) = "exe" Then
        ws.Run """" & f.Path & """", 0, False
        Exit For
    End If
Next
