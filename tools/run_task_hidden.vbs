' 计划任务静默入口：让 gzhzdfw-* 定时任务在后台跑，不弹 cmd 黑窗。
'
' 为什么需要: Windows 计划任务用「用户已登录(Interactive)」模式跑 cmd.exe 时,
' 控制台窗口会真的显示出来。burst 每 10 分钟一轮、还有 sampling / mpkeepalive /
' cloud-sync, 一天要弹十几次黑窗。
' 注意: Settings.Hidden 只影响「任务计划程序」界面里是否列出该任务, 不挡窗口。
'       wscript 的 Run(..., 0, ...) 是在 CreateProcess 时就带 SW_HIDE,
'       比 powershell -WindowStyle Hidden 更干净(后者会先建窗再隐藏, 有闪烁)。
'
' 用法(由计划任务调用, 也可手动验证):
'   wscript.exe //B //Nologo tools\run_task_hidden.vbs burst --generate --all-accounts
Option Explicit

Dim fso, sh, root, target, cmd, i, rc

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

' 本文件在 <repo>\tools\ 下, 往上一级就是仓库根目录
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
target = fso.BuildPath(root, "tools\run_task_installed.bat")
If Not fso.FileExists(target) Then
  WScript.Echo "找不到任务入口: " & target
  WScript.Quit 1
End If

' 参数原样透传给 bat（%*），每个参数单独加引号，避免含空格时被拆开
cmd = """" & target & """"
For i = 0 To WScript.Arguments.Count - 1
  cmd = cmd & " """ & WScript.Arguments(i) & """"
Next

' 第二参数 0 = SW_HIDE（不建可见窗口）, 第三参数 True = 等待结束并拿到退出码
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
