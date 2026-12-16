$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$memory = [IO.MemoryStream]::new()
$engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new([cultureinfo]'zh-CN')
try {
    [Console]::OpenStandardInput().CopyTo($memory)
    $memory.Position = 0
    $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
    $engine.SetInputToWaveStream($memory)
    while ($true) {
        try { $phrase = $engine.Recognize() }
        catch [System.InvalidOperationException] {
            if ($engine.AudioState -eq 'Stopped') { break }
            throw
        }
        if ($null -eq $phrase) { break }
        if ($phrase.Confidence -ge 0.30) {
            [Console]::Write($phrase.Text)
        }
    }
} finally {
    $engine.Dispose()
    $memory.Dispose()
}
