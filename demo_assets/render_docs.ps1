Add-Type -AssemblyName System.Drawing

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$specPath = Join-Path $root 'spec.json'
$json = [System.IO.File]::ReadAllText($specPath, [System.Text.Encoding]::UTF8)
$docs = $json | ConvertFrom-Json

$outDir = Join-Path $root 'raw'
if (!(Test-Path $outDir)) { New-Item -ItemType Directory -Path $outDir | Out-Null }

$w = 1240
$h = 1754

foreach ($doc in $docs) {
    $bmp = New-Object System.Drawing.Bitmap($w, $h)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear([System.Drawing.Color]::White)

    $ink = [System.Drawing.Color]::FromArgb(32, 36, 44)
    $gray = [System.Drawing.Color]::FromArgb(122, 130, 144)
    $lineColor = [System.Drawing.Color]::FromArgb(216, 221, 229)
    $red = [System.Drawing.Color]::FromArgb(194, 46, 46)

    $bInk = New-Object System.Drawing.SolidBrush($ink)
    $bGray = New-Object System.Drawing.SolidBrush($gray)
    $bRed = New-Object System.Drawing.SolidBrush($red)
    $pLine = New-Object System.Drawing.Pen($lineColor, 2)
    $pRed = New-Object System.Drawing.Pen($red, 4)

    $g.DrawRectangle($pLine, 40, 40, ($w - 80), ($h - 80))

    $fKicker = New-Object System.Drawing.Font('Microsoft YaHei', 12)
    $fTitle = New-Object System.Drawing.Font('Microsoft YaHei', 30, [System.Drawing.FontStyle]::Bold)
    $fMeta = New-Object System.Drawing.Font('Microsoft YaHei', 13)
    $fBody = New-Object System.Drawing.Font('Microsoft YaHei', 13)
    $fSeal = New-Object System.Drawing.Font('SimSun', 13, [System.Drawing.FontStyle]::Bold)
    $fSealSub = New-Object System.Drawing.Font('SimSun', 11)

    $g.DrawString($doc.kicker, $fKicker, $bGray, 92, 88)
    $g.DrawString($doc.title, $fTitle, $bInk, 90, 140)
    $g.DrawLine($pLine, 92, 232, ($w - 92), 232)

    $y = 272
    foreach ($m in $doc.meta) {
        $g.DrawString($m, $fMeta, $bInk, 92, $y)
        $y = $y + 46
    }

    $y = $y + 26
    foreach ($b in $doc.body) {
        if ($b -ne '') {
            $g.DrawString($b, $fBody, $bInk, 92, $y)
        }
        $y = $y + 42
    }

    # seal
    $cx = $w - 268
    $cy = $h - 320
    $r = 112
    $g.DrawEllipse($pRed, ($cx - $r), ($cy - $r), (2 * $r), (2 * $r))
    $state = $g.Save()
    $g.TranslateTransform($cx, $cy)
    $g.RotateTransform(-12)
    $fmt = New-Object System.Drawing.StringFormat
    $fmt.Alignment = [System.Drawing.StringAlignment]::Center
    $fmt.LineAlignment = [System.Drawing.StringAlignment]::Center
    $rect = New-Object System.Drawing.RectangleF(-100, -56, 200, 100)
    $g.DrawString($doc.seal, $fSeal, $bRed, $rect, $fmt)
    $rect2 = New-Object System.Drawing.RectangleF(-100, 20, 200, 40)
    $g.DrawString($doc.seal_sub, $fSealSub, $bRed, $rect2, $fmt)
    $g.Restore($state)

    $outPath = Join-Path $outDir $doc.file
    $enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
    $encParams = New-Object System.Drawing.Imaging.EncoderParameters(1)
    $encParams.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, 84)
    $bmp.Save($outPath, $enc, $encParams)

    $g.Dispose()
    $bmp.Dispose()
    Write-Output ("rendered " + $doc.file)
}
