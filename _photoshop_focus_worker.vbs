
On Error Resume Next
Dim app, jsxPath
Err.Clear
Set app = CreateObject("Photoshop.Application")
If Err.Number <> 0 Then
  WScript.StdOut.WriteLine "ok=false"
  WScript.StdOut.WriteLine "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.StdOut.WriteLine "__END__"
  WScript.Quit 1
End If
Do Until WScript.StdIn.AtEndOfStream
  jsxPath = WScript.StdIn.ReadLine
  If jsxPath = "__QUIT__" Then Exit Do
  Err.Clear
  app.Visible = True
  app.DoJavaScriptFile jsxPath
  If Err.Number <> 0 Then
    WScript.StdOut.WriteLine "ok=false"
    WScript.StdOut.WriteLine "error=" & Replace(Err.Description, vbCrLf, " ")
  Else
    WScript.StdOut.WriteLine "ok=true"
  End If
  WScript.StdOut.WriteLine "__END__"
Loop
