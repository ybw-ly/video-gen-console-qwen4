Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = "<WORKSPACE>\agentworkplace3\qwen4-video"
shell.Run """C:\py\pythonw.exe"" ""<WORKSPACE>\agentworkplace3\qwen4-video\server.py""", 0, False
