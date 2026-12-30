' tools/_autostart_daemon.vbs
' 开机/登录自启用的隐藏窗口启动器：
'   - 以窗口样式 0（隐藏）拉起 start_daemon_24x7.bat，不会弹 cmd 窗口。
'   - 传 --unattended：遵守用户 Ctrl+C 停止旗标、verify 失败不回退到 pause。
' 由「计划任务 XiaoJieDaemonAutostart」在登录时调用。

Option Explicit
Dim sh
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "D:\xiaojie"
' 0 = 隐藏窗口；False = 不等待；<nul 让批处理里的 pause 立即返回、不卡住隐藏窗口
sh.Run "cmd /c start_daemon_24x7.bat --unattended <nul", 0, False
Set sh = Nothing
