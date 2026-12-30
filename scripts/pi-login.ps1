param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Target
)

Write-Host "Forwarding local port 1455 to $Target for ChatGPT sign-in..."
Write-Host "1. Open your Pi's Daily Digest settings page (http://<pi-host>:8000/ai) and click Connect."
Write-Host "2. Complete the sign-in in your browser; leave this window open until it finishes."
Write-Host "3. Press Ctrl+C when done."
ssh -N -L 1455:127.0.0.1:1455 $Target
