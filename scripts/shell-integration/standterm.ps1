# Report command start, end and exit code to StandTerm (OSC 133).
# Load it from $PROFILE on any host: . /path/to/standterm.ps1
if (-not (Test-Path variable:global:__StandTermPrompt)) {
    $Global:__StandTermPrompt = $function:prompt
    function Global:prompt {
        $succeeded = $?
        $lastExitCode = $Global:LASTEXITCODE
        $code = if ($succeeded) { 0 } elseif ($lastExitCode) { $lastExitCode } else { 1 }
        $end = "$([char]27)\"
        $mark = "$([char]27)]133;"
        $text = & $Global:__StandTermPrompt
        $Global:LASTEXITCODE = $lastExitCode
        "${mark}D;$code$end${mark}A$end$text"
    }
    if (Test-Path function:PSConsoleHostReadLine) {
        $Global:__StandTermReadLine = $function:PSConsoleHostReadLine
        function Global:PSConsoleHostReadLine {
            $line = & $Global:__StandTermReadLine
            if ("$line".Trim()) { [Console]::Write("$([char]27)]133;C$([char]27)\") }
            $line
        }
    }
}
