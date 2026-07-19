Set fso = CreateObject("Scripting.FileSystemObject")
Set app = CreateObject("Photoshop.Application")
scriptPath = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "clear_generated_ps_layers.jsx")
app.DoJavaScriptFile scriptPath
WScript.Echo "done"
