param(
    [string]$Title = "签到完成",
    [string]$Body = "",
    [int]$Seconds = 0,
    [string]$Shot = "",
    [string]$Report = "",
    [string]$Json = "",
    [switch]$TopMost,
    [switch]$Force,
    [string]$Accent = "#0F8A4D",
    [string]$Kind = "other"
)

$items = @()
if ($Json -ne "" -and (Test-Path $Json)) {
    $cfg = Get-Content -Raw -Path $Json -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.title)   { $Title  = $cfg.title }
    if ($cfg.body)    { $Body   = $cfg.body }
    if ($cfg.seconds) { $Seconds = [int]$cfg.seconds }
    if ($cfg.shot)    { $Shot   = $cfg.shot }
    if ($cfg.report)  { $Report = $cfg.report }
    if ($cfg.accent)  { $Accent = $cfg.accent }
    if ($cfg.topmost) { $TopMost = [switch]$true }
    if ($cfg.force)   { $Force   = [switch]$true }
    if ($cfg.kind)    { $Kind    = [string]$cfg.kind }
    if ($cfg.items)   { $items  = @($cfg.items) }
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class QWin {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter,
        int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
    [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] public static extern int GetClassLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] public static extern uint SetClassLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("shell32.dll")] public static extern int SHQueryUserNotificationState(out int state);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(
        IntPtr hWnd, System.Text.StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr hWnd, out int pid);
    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int Left, Top, Right, Bottom; }
}
"@

[void][QWin]::SetProcessDPIAware()

# ---------------------------------------------------------------
# 卡片按时间依次叠在右下角：互不顶掉，最多留 3 张，超过就把最旧的收走。
# 每张卡片登记自己的 pid / 序号 / 顶部坐标，新卡据此往上垒，不会互相盖住。
# ---------------------------------------------------------------
$lockFile = Join-Path $PSScriptRoot ".card.lock"
$MAX_CARDS = 3
$script:cardKind = if ($Kind) { $Kind } else { "other" }
$script:stack = @()

try {
    if (Test-Path $lockFile) {
        $raw = Get-Content -Raw -Path $lockFile -ErrorAction SilentlyContinue
        if ($raw) {
            # 兼容老版本：文件里只有一个 pid 数字
            if ($raw.Trim() -match '^\d+$') {
                $script:stack = @()
            } else {
                $parsed = $raw | ConvertFrom-Json
                foreach ($c in @($parsed)) {
                    if ($null -ne $c.pid) {
                        $script:stack += [pscustomobject]@{
                            pid = [int]$c.pid
                            kind = [string]$c.kind
                            seq = [int]$c.seq
                            top = [int]$c.top
                            height = [int]$c.height
                        }
                    }
                }
            }
        }
    }
} catch { $script:stack = @() }

# 去掉已经退出的
$alive = @()
foreach ($c in $script:stack) {
    $p = Get-Process -Id $c.pid -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -eq "powershell") { $alive += $c }
}
$alive = @($alive | Sort-Object seq)

# 超过上限：收走最旧的那张
while ($alive.Count -ge $MAX_CARDS) {
    $oldest = $alive[0]
    Stop-Process -Id $oldest.pid -Force -ErrorAction SilentlyContinue
    if ($alive.Count -le 1) { $alive = @() } else { $alive = @($alive[1..($alive.Count - 1)]) }
}

$script:stack = $alive
$script:seqNext = 1
foreach ($c in $alive) { if ($c.seq -ge $script:seqNext) { $script:seqNext = $c.seq + 1 } }

# ---------------------------------------------------------------
# 判断「现在是不是在玩游戏」——三层判定，任一成立即视为游戏：
#   1) SHQueryUserNotificationState = 2(全屏应用) / 3(D3D 独占全屏)
#   2) 前台窗口铺满整个显示器（不是工作区）+ 没有标题栏/边框（窗口化无边框全屏）
#   3) 前台进程名命中 config.notify.game_processes 里的名单
# 浏览器 / 播放器明确排除（它们「随时可以暂停」，属于可以正常弹的场景）。
# 游戏中：照弹，但排在游戏窗口后面，不置顶、不抢焦点。
# ---------------------------------------------------------------
$script:weakDemote = 0
$inGame = $false
$gameWhy = "none"
$quns = 5
$fgProc = ""
$fgClass = ""

try { [void][QWin]::SHQueryUserNotificationState([ref]$quns) } catch { }
if ($quns -eq 2 -or $quns -eq 3) { $inGame = $true; $gameWhy = "quns=$quns" }

$fgw = [QWin]::GetForegroundWindow()
$fgFull = $false
$fgBare = $false                      # 无标题栏 / 无边框
if (-not $inGame -and $fgw -ne [IntPtr]::Zero) {
    $rc = New-Object QWin+RECT
    if ([QWin]::GetWindowRect($fgw, [ref]$rc)) {
        $mon = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $fgFull = ($rc.Left -le $mon.Left) -and ($rc.Top -le $mon.Top) -and
                  ($rc.Right -ge $mon.Right) -and ($rc.Bottom -ge $mon.Bottom)
    }
    $style = [QWin]::GetWindowLong($fgw, -16)             # GWL_STYLE
    $fgBare = (($style -band 0x00C00000) -eq 0)           # 没有 WS_CAPTION 就当作无边框
    $sb = New-Object System.Text.StringBuilder 256
    [void][QWin]::GetClassName($fgw, $sb, 256)
    $fgClass = $sb.ToString()
    $fgPid = 0
    [void][QWin]::GetWindowThreadProcessId($fgw, [ref]$fgPid)
    try { $fgProc = (Get-Process -Id $fgPid -ErrorAction Stop).ProcessName } catch { }

    # 明确「不是游戏」的进程：浏览器、播放器
    $softList = 'chrome|msedge|firefox|brave|opera|vivaldi|bilibili|vlc|potplayer|mpc-hc|mpc-be|qqplayer|wmplayer|explorer|code|idea|pycharm|notepad|windowsterminal|wt'
    $isSoft = $fgProc -match $softList -or $fgClass -match 'Chrome_WidgetWin|MozillaWindowClass|ApplicationFrameWindow|Notepad'

    # 用户自定义游戏名单
    $userGames = @()
    try {
        $cfgPath = Join-Path $PSScriptRoot "config.json"
        if (Test-Path $cfgPath) {
            $c = Get-Content -Raw -Path $cfgPath -Encoding UTF8 | ConvertFrom-Json
            if ($c.notify -and $c.notify.game_processes) { $userGames = @($c.notify.game_processes) }
            if ($c.notify -and $null -ne $c.notify.weak_demote_seconds) {
                $script:weakDemote = [int]$c.notify.weak_demote_seconds
            }
        }
    } catch { }
    $hitUser = $false
    foreach ($g in $userGames) {
        if ($g -and $fgProc -match [regex]::Escape(($g -replace '\.exe$', ''))) { $hitUser = $true }
    }

    # 常见游戏窗口类名（Unity / Unreal / SDL / GLFW / 自绘 等）
    $gameClass = $fgClass -match 'UnityPlayer|UnrealWindow|SDL_app|GLFW|RiotWindowClass|CEF-OSC-WIDGET|Valve001|TXWindow'

    if ($hitUser) { $inGame = $true; $gameWhy = "user-list:$fgProc" }
    elseif (-not $isSoft -and $fgFull -and $fgBare) { $inGame = $true; $gameWhy = "borderless-full:$fgProc" }
    elseif (-not $isSoft -and $fgFull -and $gameClass) { $inGame = $true; $gameWhy = "game-class:$fgClass" }
}


[System.Drawing.Color]$accentColor = [System.Drawing.ColorTranslator]::FromHtml($Accent)
$ink  = [System.Drawing.Color]::FromArgb(28, 32, 40)
$dim  = [System.Drawing.Color]::FromArgb(138, 146, 160)
$hair = [System.Drawing.Color]::FromArgb(238, 241, 245)

$fontTitle = New-Object System.Drawing.Font("Microsoft YaHei UI", 11.5, [System.Drawing.FontStyle]::Bold)
$fontRow   = New-Object System.Drawing.Font("Microsoft YaHei UI", 10, [System.Drawing.FontStyle]::Bold)
$fontAmount= New-Object System.Drawing.Font("Microsoft YaHei UI", 15, [System.Drawing.FontStyle]::Bold)
$fontDetail= New-Object System.Drawing.Font("Microsoft YaHei UI", 10, [System.Drawing.FontStyle]::Bold)
$fontNote  = New-Object System.Drawing.Font("Microsoft YaHei UI", 9.5)
$fontTag   = New-Object System.Drawing.Font("Microsoft YaHei UI", 8.5)
# 极简行 / 内嵌块用
$fontSite  = New-Object System.Drawing.Font("Microsoft YaHei UI", 12, [System.Drawing.FontStyle]::Bold)
$fontAmt   = New-Object System.Drawing.Font("Microsoft YaHei UI", 16, [System.Drawing.FontStyle]::Bold)
$fontChip  = New-Object System.Drawing.Font("Microsoft YaHei UI", 8.5, [System.Drawing.FontStyle]::Bold)
$fontBlk   = New-Object System.Drawing.Font("Microsoft YaHei UI", 10.5, [System.Drawing.FontStyle]::Bold)
$fontBlkDet= New-Object System.Drawing.Font("Microsoft YaHei UI", 10.5)

$tagStyle = @{
    "价格变动"       = @("#FDF3E3", "#AA6400")
    "新增模型"       = @("#E8F5EC", "#0F8A4D")
    "模型下线"       = @("#FDECEC", "#C0392B")
    "用户组倍率变动" = @("#EAF1FE", "#2F6FEB")
    "用户组变动"     = @("#EAF1FE", "#2F6FEB")
    "可用分组变动"   = @("#F0F3F8", "#44506B")
    "额度调整"       = @("#EDF2FE", "#2A5FD9")
    "签到"           = @("#E8F6EE", "#0B7A45")
    "anyrouter"      = @("#EAF1FE", "#2456C7")
    "agentrouter"    = @("#E8F6EE", "#0B7A45")
    "其他"           = @("#EFF2F6", "#5A6478")
}

$cardW = 500
$padL = 22
$innerW = $cardW - $padL * 2

$prev = [QWin]::GetForegroundWindow()

$form = New-Object System.Windows.Forms.Form
$form.Text = "通知"
$form.FormBorderStyle = "None"
$form.StartPosition = "Manual"
$form.BackColor = [System.Drawing.Color]::White
$form.TopMost = [bool]$TopMost
$form.ShowInTaskbar = $false

# 无边框窗体加一层系统投影，卡片才不像贴纸
$form.Add_HandleCreated({
    try {
        $cs = [QWin]::GetClassLong($form.Handle, -26)          # GCL_STYLE
        [void][QWin]::SetClassLong($form.Handle, -26, ($cs -bor 0x20000))   # CS_DROPSHADOW
    } catch { }
})

$titleH = [System.Windows.Forms.TextRenderer]::MeasureText(
    $Title, $fontTitle, (New-Object System.Drawing.Size($innerW, 0)), "WordBreak").Height

$y = 20
$controls = @()

# 标题前的状态圆点（替代原来那根粗色条，更轻）
$dotSize = 9
$dot = New-Object System.Windows.Forms.Panel
$dot.Size = New-Object System.Drawing.Size($dotSize, $dotSize)
$dot.Location = New-Object System.Drawing.Point($padL, ($y + 7))
$dot.BackColor = [System.Drawing.Color]::White
$dSize = $dotSize
$dot.Add_Paint({
    param($sender, $ev)
    $ev.Graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $b = New-Object System.Drawing.SolidBrush($accentColor)
    $ev.Graphics.FillEllipse($b, 0, 0, ($dSize - 1), ($dSize - 1))
    $b.Dispose()
}.GetNewClosure())
$form.Controls.Add($dot)
$controls += $dot

# 标题（深色，圆点在左）
$titleX = $padL + 16
$titleW3 = $innerW - 16
$titleH = [System.Windows.Forms.TextRenderer]::MeasureText(
    $Title, $fontTitle, (New-Object System.Drawing.Size($titleW3, 0)), "WordBreak").Height

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = $Title
$lblTitle.Font = $fontTitle
$lblTitle.ForeColor = $ink
$lblTitle.BackColor = [System.Drawing.Color]::White
$lblTitle.AutoSize = $false
$lblTitle.Size = New-Object System.Drawing.Size($titleW3, $titleH)
$lblTitle.Location = New-Object System.Drawing.Point($titleX, $y)
$form.Controls.Add($lblTitle)
$controls += $lblTitle

# 右上角时间
$nowText = (Get-Date).ToString("HH:mm")
$nowW = [System.Windows.Forms.TextRenderer]::MeasureText($nowText, $fontTag).Width + 4
$lblTime = New-Object System.Windows.Forms.Label
$lblTime.Text = $nowText
$lblTime.Font = $fontTag
$lblTime.ForeColor = $dim
$lblTime.BackColor = [System.Drawing.Color]::White
$lblTime.AutoSize = $false
$lblTime.TextAlign = "TopRight"
$lblTime.Size = New-Object System.Drawing.Size($nowW, 16)
$lblTime.Location = New-Object System.Drawing.Point(($cardW - $padL - $nowW), ($y + 3))
$form.Controls.Add($lblTime)
$controls += $lblTime

$y += $titleH + 12

if ($items.Count -gt 0) {
    for ($i = 0; $i -lt $items.Count; $i++) {
        $it = $items[$i]
        $isAmount = [bool]$it.amount

        if ($isAmount) {
            # ── 极简行：站点名在左，金额右对齐 ──
            $lineH = 38
            $amtW = 320
            $siteW4 = $innerW - $amtW

            $lbSite = New-Object System.Windows.Forms.Label
            $lbSite.Text = [string]$it.tag
            $lbSite.Font = $fontSite
            $lbSite.ForeColor = $ink
            $lbSite.BackColor = [System.Drawing.Color]::White
            $lbSite.AutoSize = $false
            $lbSite.TextAlign = "MiddleLeft"
            $lbSite.Size = New-Object System.Drawing.Size($siteW4, $lineH)
            $lbSite.Location = New-Object System.Drawing.Point($padL, $y)
            $form.Controls.Add($lbSite)
            $controls += $lbSite

            $lbAmt = New-Object System.Windows.Forms.Label
            $lbAmt.Text = [string]$it.text
            $lbAmt.Font = $fontAmt
            $lbAmt.ForeColor = $ink
            $lbAmt.BackColor = [System.Drawing.Color]::White
            $lbAmt.AutoSize = $false
            $lbAmt.TextAlign = "MiddleRight"
            $lbAmt.Size = New-Object System.Drawing.Size($amtW, $lineH)
            $lbAmt.Location = New-Object System.Drawing.Point(($cardW - $padL - $amtW), $y)
            $form.Controls.Add($lbAmt)
            $controls += $lbAmt

            $y += $lineH
            if ($i -lt $items.Count - 1) {
                $hr = New-Object System.Windows.Forms.Panel
                $hr.Location = New-Object System.Drawing.Point($padL, $y)
                $hr.Size = New-Object System.Drawing.Size($innerW, 1)
                $hr.BackColor = $hair
                $form.Controls.Add($hr)
                $y += 1
            }
            continue
        }

        # ── 内嵌块：浅灰圆角块，标签 + 名称 + 详情 ──
        $tagText = [string]$it.tag
        $rowText = [string]$it.text
        $detail = [string]$it.detail
        $siteName = [string]$it.site

        $style = $tagStyle[$tagText]
        if (-not $style) {
            foreach ($k in @($tagStyle.Keys)) {
                if ($k -ne "其他" -and $tagText.StartsWith($k, [System.StringComparison]::OrdinalIgnoreCase)) {
                    $style = $tagStyle[$k]
                    break
                }
            }
        }
        if (-not $style) { $style = $tagStyle["其他"] }
        [System.Drawing.Color]$chipBg = [System.Drawing.ColorTranslator]::FromHtml($style[0])
        [System.Drawing.Color]$chipFg = [System.Drawing.ColorTranslator]::FromHtml($style[1])

        $blkPadX = 13
        $blkPadY = 11
        $chipH = 20
        $tagW = [System.Windows.Forms.TextRenderer]::MeasureText($tagText, $fontChip).Width + 14

        # 名称占满整行宽度，长标题也能放下；站点名放标签那一行的右侧
        $nameW = $innerW - $blkPadX * 2
        $siteW = 0
        if ($siteName -ne "") {
            $siteW = [System.Windows.Forms.TextRenderer]::MeasureText($siteName, $fontTag).Width + 4
        }

        $nameH = [System.Windows.Forms.TextRenderer]::MeasureText(
            $rowText, $fontBlk, (New-Object System.Drawing.Size($nameW, 0)), "WordBreak").Height

        $detH = 0
        if ($detail -ne "") {
            $detH = [System.Windows.Forms.TextRenderer]::MeasureText(
                $detail, $fontBlkDet,
                (New-Object System.Drawing.Size($nameW, 0)), "WordBreak").Height
        }

        $blkH = $blkPadY + $chipH + 5 + $nameH `
              + $(if ($detH -gt 0) { 3 + $detH } else { 0 }) + $blkPadY

        $blk = New-Object System.Windows.Forms.Panel
        $blk.Size = New-Object System.Drawing.Size($innerW, $blkH)
        $blk.Location = New-Object System.Drawing.Point($padL, $y)
        $blk.BackColor = [System.Drawing.Color]::White
        $blkW = $innerW; $blkHH = $blkH
        $blk.Add_Paint({
            param($s, $e)
            $g = $e.Graphics
            $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
            $pp = New-Object System.Drawing.Drawing2D.GraphicsPath
            $rr = 11
            $pp.AddArc(0, 0, $rr * 2, $rr * 2, 180, 90)
            $pp.AddArc($blkW - $rr * 2, 0, $rr * 2, $rr * 2, 270, 90)
            $pp.AddArc($blkW - $rr * 2, $blkHH - $rr * 2, $rr * 2, $rr * 2, 0, 90)
            $pp.AddArc(0, $blkHH - $rr * 2, $rr * 2, $rr * 2, 90, 90)
            $pp.CloseFigure()
            $br = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(247, 249, 252))
            $g.FillPath($br, $pp)
            $br.Dispose(); $pp.Dispose()
        }.GetNewClosure())
        $form.Controls.Add($blk)
        $controls += $blk

        $chip = New-Object System.Windows.Forms.Panel
        $chip.Size = New-Object System.Drawing.Size($tagW, $chipH)
        $chip.Location = New-Object System.Drawing.Point($blkPadX, $blkPadY)
        $chip.BackColor = [System.Drawing.Color]::FromArgb(247, 249, 252)
        $cW = $tagW; $cH = $chipH; $cText = $tagText
        $cBg = $chipBg; $cFg = $chipFg; $cFont = $fontChip
        $chip.Add_Paint({
            param($s, $e)
            $g = $e.Graphics
            $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
            $pp = New-Object System.Drawing.Drawing2D.GraphicsPath
            $d = [Math]::Min($cH, 20)
            $pp.AddArc(0, 0, $d, $d, 180, 90)
            $pp.AddArc($cW - $d, 0, $d, $d, 270, 90)
            $pp.AddArc($cW - $d, $cH - $d, $d, $d, 0, 90)
            $pp.AddArc(0, $cH - $d, $d, $d, 90, 90)
            $pp.CloseFigure()
            $br = New-Object System.Drawing.SolidBrush($cBg)
            $g.FillPath($br, $pp)
            $br.Dispose()
            $sf = New-Object System.Drawing.StringFormat
            $sf.Alignment = [System.Drawing.StringAlignment]::Center
            $sf.LineAlignment = [System.Drawing.StringAlignment]::Center
            $tb = New-Object System.Drawing.SolidBrush($cFg)
            $g.DrawString($cText, $cFont, $tb, (New-Object System.Drawing.RectangleF(0, 0, $cW, $cH)), $sf)
            $tb.Dispose(); $sf.Dispose(); $pp.Dispose()
        }.GetNewClosure())
        $blk.Controls.Add($chip)
        $controls += $chip

        if ($siteW -gt 0) {
            $lbSite2 = New-Object System.Windows.Forms.Label
            $lbSite2.Text = $siteName
            $lbSite2.Font = $fontTag
            $lbSite2.ForeColor = [System.Drawing.Color]::FromArgb(150, 158, 172)
            $lbSite2.BackColor = [System.Drawing.Color]::FromArgb(247, 249, 252)
            $lbSite2.AutoSize = $false
            $lbSite2.TextAlign = "MiddleRight"
            $lbSite2.Size = New-Object System.Drawing.Size($siteW, $chipH)
            $lbSite2.Location = New-Object System.Drawing.Point(($innerW - $blkPadX - $siteW), $blkPadY)
            $blk.Controls.Add($lbSite2)
            $controls += $lbSite2
        }

        $lbName = New-Object System.Windows.Forms.Label
        $lbName.Text = $rowText
        $lbName.Font = $fontBlk
        $lbName.ForeColor = $ink
        $lbName.BackColor = [System.Drawing.Color]::FromArgb(247, 249, 252)
        $lbName.AutoSize = $false
        $lbName.AutoEllipsis = $false
        $lbName.TextAlign = "TopLeft"
        $lbName.Size = New-Object System.Drawing.Size($nameW, $nameH)
        $lbName.Location = New-Object System.Drawing.Point($blkPadX, ($blkPadY + $chipH + 5))
        $blk.Controls.Add($lbName)
        $controls += $lbName

        if ($detH -gt 0) {
            $lbDet2 = New-Object System.Windows.Forms.Label
            $lbDet2.Text = $detail
            $lbDet2.Font = $fontBlkDet
            $lbDet2.ForeColor = [System.Drawing.Color]::FromArgb(107, 114, 128)
            $lbDet2.BackColor = [System.Drawing.Color]::FromArgb(247, 249, 252)
            $lbDet2.AutoSize = $false
            $lbDet2.TextAlign = "TopLeft"
            $lbDet2.Size = New-Object System.Drawing.Size($nameW, $detH)
            $lbDet2.Location = New-Object System.Drawing.Point($blkPadX, ($blkPadY + $chipH + 5 + $nameH + 3))
            $blk.Controls.Add($lbDet2)
            $controls += $lbDet2
        }

        $y += $blkH + 7
    }
} else {
    $lines = @($Body -split "\|\|" | Where-Object { $_ -ne "" })
    if ($lines.Count -gt 0) {
        $bodyText = ($lines -join [Environment]::NewLine)
        $bodyH = [System.Windows.Forms.TextRenderer]::MeasureText(
            $bodyText, $fontDetail, (New-Object System.Drawing.Size($innerW, 0)), "WordBreak").Height
        $lblBody = New-Object System.Windows.Forms.Label
        $lblBody.Text = $bodyText
        $lblBody.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 10)
        $lblBody.ForeColor = $ink
        $lblBody.BackColor = [System.Drawing.Color]::White
        $lblBody.AutoSize = $false
        $lblBody.Size = New-Object System.Drawing.Size($innerW, ($bodyH + 4))
        $lblBody.Location = New-Object System.Drawing.Point($padL, $y)
        $form.Controls.Add($lblBody)
        $controls += $lblBody
        $y += $bodyH + 4
    }
}

$cardH = $y + 22
$form.ClientSize = New-Object System.Drawing.Size($cardW, $cardH)

$r = 16
$geo = New-Object System.Drawing.Drawing2D.GraphicsPath
$geo.AddArc(0, 0, $r * 2, $r * 2, 180, 90)
$geo.AddArc($cardW - $r * 2, 0, $r * 2, $r * 2, 270, 90)
$geo.AddArc($cardW - $r * 2, $cardH - $r * 2, $r * 2, $r * 2, 0, 90)
$geo.AddArc(0, $cardH - $r * 2, $r * 2, $r * 2, 90, 90)
$geo.CloseFigure()
$form.Region = New-Object System.Drawing.Region($geo)

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea

# 从右下角往上垒：先占最下面，已有卡片则叠到它上方
$posY = $wa.Bottom - $cardH - 16
foreach ($c in $script:stack) {
    $cand = [int]$c.top - $cardH - 12
    if ($cand -lt $posY) { $posY = $cand }
}
if ($posY -lt ($wa.Top + 8)) { $posY = $wa.Top + 8 }
$form.Location = New-Object System.Drawing.Point(($wa.Right - $cardW - 16), $posY)

# 登记自己，后来的卡片会往我上面叠
try {
    $list = @($script:stack) + @([pscustomobject]@{
        pid = $PID; kind = $script:cardKind; seq = $script:seqNext
        top = $posY; height = $cardH
    })
    ($list | ConvertTo-Json -Compress -Depth 4) | Set-Content -Path $lockFile -Encoding UTF8
} catch { }

foreach ($c in $controls) { $c.Add_Click({ $form.Close() }) }
$form.Add_Click({ $form.Close() })

$form.Add_Shown({
    if ($inGame) {
        # 游戏 / 全屏应用中：照弹，但不置顶、不抢焦点、排在游戏窗口后面
        # （不遮挡画面，也不需要你去点掉，退出游戏自然就看到）
        $fg = [QWin]::GetForegroundWindow()
        if ($fg -ne [IntPtr]::Zero) {
            $script:behindFg = [QWin]::SetWindowPos($form.Handle, $fg, 0, 0, 0, 0,
                0x0001 -bor 0x0002 -bor 0x0010)               # NOSIZE|NOMOVE|NOACTIVATE
        }
    } elseif ($Force) {
        # 普通场景 + 强提醒：置顶并抢前台
        $form.TopMost = $true
        [void][QWin]::BringWindowToTop($form.Handle)
        [void][QWin]::SetForegroundWindow($form.Handle)
    } else {
        # 普通场景 + 弱提醒：置顶显示（不会挡事），焦点留在你原来的窗口
        $form.TopMost = $true
        if ($prev -ne [IntPtr]::Zero) {
            Start-Sleep -Milliseconds 80
            [void][QWin]::SetForegroundWindow($prev)
        }
        # 卡片不再自动退到后面：就停在右下角，直到你点掉它或被更新的卡片顶替
    }
})

# 关闭时把自己从堆叠列表里摘掉，后面的卡片据此重新计算位置
$form.Add_FormClosed({
    try {
        if (Test-Path $lockFile) {
            $raw = Get-Content -Raw -Path $lockFile -ErrorAction SilentlyContinue
            if ($raw -and $raw.Trim() -notmatch '^\d+$') {
                $list = @($raw | ConvertFrom-Json) | Where-Object { [int]$_.pid -ne $PID }
                if (@($list).Count -gt 0) {
                    (@($list) | ConvertTo-Json -Compress -Depth 4) | Set-Content -Path $lockFile -Encoding UTF8
                } else {
                    Remove-Item $lockFile -Force -ErrorAction SilentlyContinue
                }
            }
        }
    } catch { }
})

$keep = New-Object System.Windows.Forms.Timer
$keep.Interval = 2000
$keep.Add_Tick({ try { if ($TopMost) { $form.TopMost = $true } } catch { } })
if ($TopMost) { $keep.Start() }

if ($Shot -ne "") {
    $shotTimer = New-Object System.Windows.Forms.Timer
    $shotTimer.Interval = 700
    $shotTimer.Add_Tick({
        try {
            $ftW = $form.Width; $ftH = $form.Height
            $bmp = New-Object System.Drawing.Bitmap($ftW, $ftH)
            $form.DrawToBitmap($bmp, (New-Object System.Drawing.Rectangle(0, 0, $ftW, $ftH)))
            # 放大 2 倍再存，预览图不至于糊成一团
            $big = New-Object System.Drawing.Bitmap(($ftW * 2), ($ftH * 2))
            $bg = [System.Drawing.Graphics]::FromImage($big)
            $bg.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $bg.DrawImage($bmp, 0, 0, $big.Width, $big.Height)
            $bg.Dispose()
            $big.Save($Shot, [System.Drawing.Imaging.ImageFormat]::Png)
            $big.Dispose()
            $bmp.Dispose()
        } catch { }
        $shotTimer.Stop()
        $form.Close()          # 截图模式：拍完就关，不留在屏幕上
    })
    $shotTimer.Start()
}

if ($Report -ne "") {
    $repT = New-Object System.Windows.Forms.Timer
    $repT.Interval = 800
    $repT.Add_Tick({
        $info = [ordered]@{
            handle = [int]$form.Handle; visible = [bool]$form.Visible
            topmost = [bool]$form.TopMost; items = $items.Count
            behindFg = [bool]$script:behindFg
            inGame = [bool]$inGame
            gameWhy = $gameWhy
            fgProc = $fgProc
            fgClass = $fgClass
            fgFull = [bool]$fgFull
            fgBare = [bool]$fgBare
            fgSoft = [bool]$isSoft
            quns = $quns
            tray = [bool]$script:trayOk
            w = $form.Width; h = $form.Height; x = $form.Bounds.X; y = $form.Bounds.Y
        }
        $info | ConvertTo-Json | Set-Content -Path $Report -Encoding UTF8
        $repT.Stop()
    })
    $repT.Start()
}

if ($Seconds -gt 0) {
    $auto = New-Object System.Windows.Forms.Timer
    $auto.Interval = $Seconds * 1000
    $auto.Add_Tick({ $form.Close() })
    $auto.Start()
}

# ---------------------------------------------------------------
# 托盘图标：这条提醒没被点掉之前一直挂在托盘，卡片退到后面也能看见
#   左键 / 右键「显示提醒」→ 把卡片叫回最前
#   右键「打开面板」→ 打开 http://127.0.0.1:8778/
#   右键「关闭提醒」→ 等于点掉卡片
# ---------------------------------------------------------------
function New-RoundedPath([double]$x, [double]$y, [double]$w, [double]$h, [double]$r) {
    $p = New-Object System.Drawing.Drawing2D.GraphicsPath
    $p.AddArc($x, $y, $r * 2, $r * 2, 180, 90)
    $p.AddArc($x + $w - $r * 2, $y, $r * 2, $r * 2, 270, 90)
    $p.AddArc($x + $w - $r * 2, $y + $h - $r * 2, $r * 2, $r * 2, 0, 90)
    $p.AddArc($x, $y + $h - $r * 2, $r * 2, $r * 2, 90, 90)
    $p.CloseFigure()
    return $p
}

$tray = $null
try {
    # 128px 上画铃铛，再高质量缩到 32px（直接画 32 会糊）
    $big = New-Object System.Drawing.Bitmap(128, 128)
    $gB = [System.Drawing.Graphics]::FromImage($big)
    $gB.SmoothingMode = "AntiAlias"
    $gB.Clear([System.Drawing.Color]::Transparent)
    $brBg = New-Object System.Drawing.SolidBrush($accentColor)
    $gB.FillPath($brBg, (New-RoundedPath 2 2 124 124 30))

    $brW = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::White)
    $bell = New-Object System.Drawing.Drawing2D.GraphicsPath
    $bell.AddArc(40, 26, 48, 48, 180, 180)
    $bell.AddLine(88, 50, 88, 76)
    $bell.AddLine(88, 76, 40, 76)
    $bell.AddLine(40, 76, 40, 50)
    $bell.CloseFigure()
    $gB.FillPath($brW, $bell)
    $gB.FillPath($brW, (New-RoundedPath 32 72 64 14 7))    # 底沿
    $gB.FillEllipse($brW, 56, 88, 16, 14)                  # 铃舌
    $gB.Dispose()

    $icoBmp = New-Object System.Drawing.Bitmap(32, 32)
    $gIco = [System.Drawing.Graphics]::FromImage($icoBmp)
    $gIco.InterpolationMode = "HighQualityBicubic"
    $gIco.PixelOffsetMode = "HighQuality"
    $gIco.DrawImage($big, 0, 0, 32, 32)
    $gIco.Dispose()
    $big.Dispose()
    if ($env:RW_TRAY_PNG) { $icoBmp.Save($env:RW_TRAY_PNG, [System.Drawing.Imaging.ImageFormat]::Png) }

    $tray = New-Object System.Windows.Forms.NotifyIcon
    $tray.Icon = [System.Drawing.Icon]::FromHandle($icoBmp.GetHicon())
    $tip = $Title
    if ($tip.Length -gt 60) { $tip = $tip.Substring(0, 60) }
    $tray.Text = $tip
    $tray.Visible = $true

    $showCard = {
        try {
            $form.WindowState = "Normal"
            [void][QWin]::ShowWindow($form.Handle, 5)
            [void][QWin]::BringWindowToTop($form.Handle)
            [void][QWin]::SetForegroundWindow($form.Handle)
        } catch { }
    }

    $menu = New-Object System.Windows.Forms.ContextMenuStrip
    $miShow = $menu.Items.Add("显示这条提醒")
    $miShow.Add_Click($showCard)
    $miPanel = $menu.Items.Add("打开面板")
    $miPanel.Add_Click({ try { Start-Process "http://127.0.0.1:8778/" } catch { } })
    $miClose = $menu.Items.Add("关闭提醒")
    $miClose.Add_Click({ $form.Close() })
    $tray.ContextMenuStrip = $menu
    $tray.Add_MouseClick({ param($s, $e) if ($e.Button -eq "Left") { & $showCard } })
    $script:trayOk = $true
} catch {
    $script:trayOk = $false
}

$form.ShowDialog() | Out-Null

if ($tray) {
    $tray.Visible = $false
    $tray.Dispose()
}
$form.Dispose()
