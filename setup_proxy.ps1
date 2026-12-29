# setup_proxy.ps1 - Windows 版 sing-box 代理初始化（Auto-Renew-Bothosting 用）
# 读取环境变量 NODE_LINK，生成 sing-box 配置并在后台启动 socks5://127.0.0.1:1080
# 成功后将 IS_PROXY / PROXY_SERVER 写入 $env:GITHUB_ENV，供后续步骤使用
# 说明：所有下载与运行文件放在 $env:RUNNER_TEMP\autorenew-proxy，不污染仓库工作区

$ErrorActionPreference = "Stop"

function Write-EnvLine([string]$line) {
    if ($env:GITHUB_ENV) {
        [System.IO.File]::AppendAllText($env:GITHUB_ENV, $line + "`n", (New-Object System.Text.UTF8Encoding($false)))
    } else {
        Write-Host "[ENV] $line"
    }
}

function Fail-Proxy([string]$msg) {
    Write-Host "[ERROR] $msg"
    Write-EnvLine "IS_PROXY=false"
    exit 1
}

$NODE_LINK = $env:NODE_LINK
if ([string]::IsNullOrWhiteSpace($NODE_LINK)) {
    Write-Host "[INFO] NODE_LINK 为空, 不使用代理"
    Write-EnvLine "IS_PROXY=false"
    exit 0
}
$NODE_LINK = $NODE_LINK.Trim()
if ($NODE_LINK.Length -gt 4096 -or $NODE_LINK -match '[\x00-\x1f\x7f]') {
    Fail-Proxy "NODE_LINK 过长或包含非法控制字符"
}

# ---------------- 工作目录 ----------------
if ($env:RUNNER_TEMP) {
    $workDir = Join-Path $env:RUNNER_TEMP "katabump-proxy"
} else {
    $workDir = Join-Path (Get-Location) ".autorenew-proxy"
}
if (Test-Path $workDir) {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $workDir
}
New-Item -ItemType Directory -Force -Path $workDir | Out-Null

function Test-LocalPort([int]$Port, [int]$TimeoutMs = 500) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

# ---------------- 下载 sing-box (Windows) ----------------
$version = "1.13.16"
try {
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/SagerNet/sing-box/releases/latest" `
        -Headers @{ "User-Agent" = "GitHubActions" } -TimeoutSec 30
    if ($rel.tag_name) {
        $v = ([string]$rel.tag_name).TrimStart("v")
        if ($v -match '^\d+\.\d+\.\d+$') { $version = $v }
    }
} catch {
    Write-Host "[WARN] 获取最新版本失败, 使用默认版本 $version"
}

$exePath = Join-Path $workDir "sing-box.exe"
$downloaded = $false
$versions = @($version)
if ($version -ne "1.13.16") { $versions += "1.13.16" }

foreach ($v in $versions) {
    $zipName = "sing-box-$v-windows-amd64.zip"
    $zipUrl = "https://github.com/SagerNet/sing-box/releases/download/v$v/$zipName"
    $zipPath = Join-Path $workDir $zipName
    try {
        Write-Host "[INFO] 下载 $zipUrl"
        Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing -TimeoutSec 180
        $hash = (Get-FileHash -Algorithm SHA256 -Path $zipPath).Hash.ToLower()
        Write-Host "[INFO] $zipName SHA-256: $hash"
        if ($env:SINGBOX_SHA256) {
            $expect = $env:SINGBOX_SHA256.Trim().ToLower()
            if ($hash -ne $expect) {
                Write-Host "[WARN] SHA-256 与 SINGBOX_SHA256 不一致，拒绝使用该文件"
                Remove-Item -Force -ErrorAction SilentlyContinue $zipPath
                continue
            }
        }
        $extractDir = Join-Path $workDir "extract"
        if (Test-Path $extractDir) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $extractDir }
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
        $exe = Get-ChildItem -Path $extractDir -Recurse -Filter "sing-box.exe" | Select-Object -First 1
        if (-not $exe) {
            Write-Host "[WARN] 解压后未找到 sing-box.exe"
            continue
        }
        if ($exe.Length -lt 1048576) {
            Write-Host "[WARN] sing-box.exe 大小异常 ($($exe.Length) bytes)"
            continue
        }
        $fs = [System.IO.File]::OpenRead($exe.FullName)
        try {
            $b1 = $fs.ReadByte(); $b2 = $fs.ReadByte()
        } finally {
            $fs.Close()
        }
        if ($b1 -ne 0x4D -or $b2 -ne 0x5A) {
            Write-Host "[WARN] sing-box.exe 不是有效的 Windows 可执行文件（缺少 MZ 头）"
            continue
        }
        Copy-Item $exe.FullName $exePath -Force
        $downloaded = $true
        break
    } catch {
        Write-Host "[WARN] 下载或解压 sing-box v$v 失败: $($_.Exception.Message)"
    }
}
if (-not $downloaded) {
    Fail-Proxy "无法获取可用的 sing-box.exe"
}
Write-Host "[INFO] sing-box.exe 就绪: $exePath"

# ---------------- 解析 NODE_LINK ----------------
function Split-HostPort([string]$hp) {
    $hp = $hp.Trim().TrimEnd("/")
    if ($hp.StartsWith("[")) {
        $end = $hp.IndexOf("]")
        if ($end -gt 0) {
            $hostPart = $hp.Substring(1, $end - 1)
            $rest = $hp.Substring($end + 1)
            if ($rest.StartsWith(":")) { return @($hostPart, $rest.Substring(1)) }
            return @($hostPart, "")
        }
    }
    $i = $hp.LastIndexOf(":")
    if ($i -lt 0) { return @($hp, "") }
    return @($hp.Substring(0, $i), $hp.Substring($i + 1))
}

function Get-SplitQuery([string]$s) {
    $i = $s.IndexOf("?")
    if ($i -lt 0) { return @($s, "") }
    return @($s.Substring(0, $i), $s.Substring($i + 1))
}

function Decode-Val([string]$v) {
    if ([string]::IsNullOrEmpty($v)) { return "" }
    try { return [uri]::UnescapeDataString($v) } catch { return $v }
}

function Get-QueryVal([string]$query, [string]$key) {
    if ([string]::IsNullOrEmpty($query)) { return "" }
    foreach ($part in $query.Split("&")) {
        $kv = $part.Split("=", 2)
        if ($kv[0] -eq $key -and $kv.Length -gt 1) { return (Decode-Val $kv[1]) }
    }
    return ""
}

function Is-TrueVal([string]$v) {
    $lv = ([string]$v).ToLower()
    return ($lv -eq "1" -or $lv -eq "true")
}

$link = $NODE_LINK
if ($link.Contains("#")) { $link = $link.Substring(0, $link.IndexOf("#")) }
$idx = $link.IndexOf("://")
if ($idx -le 0) {
    Fail-Proxy "无法解析 NODE_LINK（缺少协议前缀）"
}
$proto = $link.Substring(0, $idx).ToLower()
if ($proto -notmatch '^[a-z0-9]+$') {
    Fail-Proxy "NODE_LINK 协议名不合法"
}
$content = $link.Substring($idx + 3)
Write-Host "[INFO] 节点协议: $proto"

$type = ""; $server = ""; $port = ""; $uuid = ""; $flow = ""
$ttype = "tcp"; $tpath = "/"; $thost = ""; $sec = "none"; $sni = ""
$fp = "chrome"; $pbk = ""; $sid = ""
$password = ""; $up = 100; $down = 100; $obfs = ""; $auth = ""
$congestion = "bbr"; $udp_over_stream = $true; $zerortt = $false
$username = ""; $password2 = ""; $socksver = "5"
$insecure = $false; $alpn = ""

switch ($proto) {
    "vless" {
        $at = $content.IndexOf("@")
        if ($at -lt 0) { Fail-Proxy "vless 链接缺少 @" }
        $uuid = $content.Substring(0, $at)
        $rest = $content.Substring($at + 1)
        $parts = Get-SplitQuery $rest
        $hp = Split-HostPort $parts[0]
        $server = $hp[0]; $port = $hp[1]; $query = $parts[1]
        $type = "vless"
        $flow = Get-QueryVal $query "flow"
        $t = Get-QueryVal $query "type"; if ($t) { $ttype = $t }
        $p = Get-QueryVal $query "path"
        if ($p) { $tpath = $p.Split("?")[0] }
        $h = Get-QueryVal $query "host"; if ($h) { $thost = $h }
        $s = Get-QueryVal $query "security"; if ($s) { $sec = $s }
        $sn = Get-QueryVal $query "sni"; if ($sn) { $sni = $sn }
        $f = Get-QueryVal $query "fp"; if ($f) { $fp = $f }
        $pb = Get-QueryVal $query "pbk"; if ($pb) { $pbk = $pb }
        $si = Get-QueryVal $query "sid"; if ($si) { $sid = $si }
        if ((Is-TrueVal (Get-QueryVal $query "insecure")) -or (Is-TrueVal (Get-QueryVal $query "allowInsecure"))) { $insecure = $true }
        if (-not $thost) { $thost = $server }
        if (-not $sni) { $sni = $server }
    }
    "vmess" {
        $b64 = $content
        $mod = $b64.Length % 4
        if ($mod -eq 2) { $b64 += "==" } elseif ($mod -eq 3) { $b64 += "=" }
        try {
            $json = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64))
            $o = $json | ConvertFrom-Json
        } catch {
            Fail-Proxy "VMess 链接解码失败"
        }
        $server = [string]$o.add
        if ($o.port) { $port = [string]$o.port } else { $port = "443" }
        $uuid = [string]$o.id
        if ($o.net) { $ttype = [string]$o.net } else { $ttype = "tcp" }
        if ($o.tls) { $sec = [string]$o.tls } else { $sec = "" }
        if ($o.sni) { $sni = [string]$o.sni }
        if ($o.host) { $thost = [string]$o.host } else { $thost = $server }
        $p = if ($o.path) { [string]$o.path } else { "/" }
        $tpath = $p.Split("?")[0]
        if ($o.fp) { $fp = [string]$o.fp } else { $fp = "chrome" }
        $type = "vmess"
        if (-not $sni) { $sni = $server }
        if (-not $thost) { $thost = $server }
    }
    "trojan" {
        $at = $content.IndexOf("@")
        if ($at -lt 0) { Fail-Proxy "trojan 链接缺少 @" }
        $password = $content.Substring(0, $at)
        $rest = $content.Substring($at + 1)
        $parts = Get-SplitQuery $rest
        $hp = Split-HostPort $parts[0]
        $server = $hp[0]; $port = $hp[1]; $query = $parts[1]
        $type = "trojan"
        $t = Get-QueryVal $query "type"; if ($t) { $ttype = $t }
        $p = Get-QueryVal $query "path"
        if ($p) { $tpath = $p.Split("?")[0] }
        $h = Get-QueryVal $query "host"; if ($h) { $thost = $h }
        $sn = Get-QueryVal $query "sni"; if ($sn) { $sni = $sn }
        $f = Get-QueryVal $query "fp"; if ($f) { $fp = $f }
        if ((Is-TrueVal (Get-QueryVal $query "insecure")) -or (Is-TrueVal (Get-QueryVal $query "allowInsecure"))) { $insecure = $true }
        if (-not $thost) { $thost = $server }
        if (-not $sni) { $sni = $server }
    }
    { $_ -in @("hysteria2", "hy2") } {
        $at = $content.IndexOf("@")
        if ($at -ge 0) { $auth = $content.Substring(0, $at); $rest = $content.Substring($at + 1) } else { $auth = ""; $rest = $content }
        $parts = Get-SplitQuery $rest
        $hp = Split-HostPort ($parts[0].TrimEnd("/"))
        $server = $hp[0]; $port = $hp[1]; $query = $parts[1]
        $type = "hysteria2"
        $ob = Get-QueryVal $query "obfs"; if ($ob) { $obfs = $ob }
        $sn = Get-QueryVal $query "sni"; if ($sn) { $sni = $sn }
        $f = Get-QueryVal $query "fp"; if ($f) { $fp = $f }
        if ((Is-TrueVal (Get-QueryVal $query "insecure")) -or (Is-TrueVal (Get-QueryVal $query "allowInsecure"))) { $insecure = $true }
        if (-not $sni) { $sni = $server }
    }
    "tuic" {
        $at = $content.IndexOf("@")
        if ($at -lt 0) { Fail-Proxy "tuic 链接缺少 @" }
        $uuid_pass = $content.Substring(0, $at)
        $rest = $content.Substring($at + 1)
        $uuid_pass_clean = Decode-Val $uuid_pass
        $ci = $uuid_pass_clean.LastIndexOf(":")
        if ($ci -ge 0) {
            $uuid = $uuid_pass_clean.Substring(0, $ci)
            $password2 = $uuid_pass_clean.Substring($ci + 1)
        } else {
            $uuid = $uuid_pass_clean
            $password2 = ""
        }
        $parts = Get-SplitQuery $rest
        $hp = Split-HostPort $parts[0]
        $server = $hp[0]; $port = $hp[1]; $query = $parts[1]
        $type = "tuic"
        $sn = Get-QueryVal $query "sni"; if ($sn) { $sni = $sn }
        $f = Get-QueryVal $query "fp"; if ($f) { $fp = $f }
        if ((Is-TrueVal (Get-QueryVal $query "insecure")) -or (Is-TrueVal (Get-QueryVal $query "allowInsecure"))) { $insecure = $true }
        $cc = Get-QueryVal $query "congestion_control"; if ($cc) { $congestion = $cc }
        $al = Get-QueryVal $query "alpn"; if ($al) { $alpn = $al }
        if (-not $sni) { $sni = $server }
    }
    "anytls" {
        $at = $content.IndexOf("@")
        if ($at -lt 0) { Fail-Proxy "anytls 链接缺少 @" }
        $password = $content.Substring(0, $at)
        $rest = $content.Substring($at + 1)
        $parts = Get-SplitQuery $rest
        $hp = Split-HostPort $parts[0]
        $server = $hp[0]; $port = $hp[1]; $query = $parts[1]
        $type = "anytls"
        $sn = Get-QueryVal $query "sni"; if ($sn) { $sni = $sn }
        $f = Get-QueryVal $query "fp"; if ($f) { $fp = $f }
        if ((Is-TrueVal (Get-QueryVal $query "insecure")) -or (Is-TrueVal (Get-QueryVal $query "allowInsecure"))) { $insecure = $true }
        if (-not $sni) { $sni = $server }
    }
    { $_ -in @("socks5", "socks") } {
        $at = $content.IndexOf("@")
        if ($at -ge 0) {
            $user_pass = $content.Substring(0, $at)
            $host_port = $content.Substring($at + 1)
            $decoded = ""
            try {
                $decoded = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($user_pass))
            } catch { $decoded = "" }
            if ($decoded -and $decoded.Contains(":")) {
                $ci = $decoded.IndexOf(":")
                $username = $decoded.Substring(0, $ci)
                $password2 = $decoded.Substring($ci + 1)
            } elseif ($user_pass.Contains(":")) {
                $ci = $user_pass.IndexOf(":")
                $username = $user_pass.Substring(0, $ci)
                $password2 = $user_pass.Substring($ci + 1)
            } else {
                $username = $user_pass
                $password2 = ""
            }
        } else {
            $host_port = $content
        }
        $hp = Split-HostPort $host_port
        $server = $hp[0]; $port = $hp[1]; $type = "socks"
    }
    default {
        Fail-Proxy "不支持的协议: $proto"
    }
}

# ---------------- 参数校验 ----------------
$server = ([string]$server).Trim()
$port = ([string]$port).Trim()
if ([string]::IsNullOrEmpty($server) -or $server.Length -gt 253 -or $server -notmatch '^[A-Za-z0-9._:-]+$') {
    Fail-Proxy "节点 server 解析失败或含非法字符"
}
$portNum = 0
if (-not [int]::TryParse($port, [ref]$portNum) -or $portNum -lt 1 -or $portNum -gt 65535) {
    Fail-Proxy "节点端口不合法: $port"
}
if ($type -in @("vless", "vmess", "tuic") -and $uuid -notmatch '^[A-Za-z0-9-]{8,64}$') {
    Fail-Proxy "$type 节点的 UUID 格式不合法"
}
if ($type -in @("trojan", "anytls") -and [string]::IsNullOrEmpty($password)) {
    Fail-Proxy "$type 节点缺少密码"
}
if ($type -eq "vless" -and $sec -eq "reality" -and [string]::IsNullOrEmpty($pbk)) {
    Fail-Proxy "vless reality 节点缺少 pbk"
}

# ---------------- 生成 sing-box 配置 ----------------
$outbound = [ordered]@{
    type        = $type
    tag         = "proxy"
    server      = $server
    server_port = $portNum
}

switch ($type) {
    "vless" {
        $outbound.uuid = $uuid
        if ($flow) { $outbound.flow = $flow }
        if ($ttype -ne "tcp") {
            $outbound.transport = @{ type = $ttype; path = $tpath; headers = @{ Host = $thost } }
        }
        $tlsEnabled = ($sec -eq "tls" -or $sec -eq "reality")
        $tls = [ordered]@{
            enabled     = $tlsEnabled
            server_name = $sni
            insecure    = $insecure
            utls        = @{ enabled = $true; fingerprint = $fp }
        }
        if ($sec -eq "reality") {
            $tls.reality = @{ enabled = $true; public_key = $pbk; short_id = $sid }
        }
        $outbound.tls = $tls
    }
    "vmess" {
        $outbound.uuid = $uuid
        $outbound.security = "auto"
        $outbound.transport = @{ type = $ttype; path = $tpath; headers = @{ Host = $thost } }
        $outbound.tls = @{
            enabled     = ($sec -eq "tls")
            server_name = $sni
            insecure    = $insecure
            utls        = @{ enabled = $true; fingerprint = $fp }
        }
    }
    "trojan" {
        $outbound.password = $password
        $outbound.transport = @{ type = $ttype; path = $tpath; headers = @{ Host = $thost } }
        $outbound.tls = @{
            enabled     = $true
            server_name = $sni
            insecure    = $insecure
            utls        = @{ enabled = $true; fingerprint = $fp }
        }
    }
    "hysteria2" {
        $outbound.up_mbps = $up
        $outbound.down_mbps = $down
        if ($obfs) { $outbound.obfs = @{ type = "salamander"; password = $obfs } }
        if ($auth) { $outbound.password = $auth }
        $outbound.tls = @{ enabled = $true; server_name = $sni; insecure = $insecure }
    }
    "tuic" {
        $outbound.uuid = $uuid
        if ($password2) { $outbound.password = $password2 }
        $outbound.congestion_control = $congestion
        $outbound.udp_over_stream = $udp_over_stream
        $outbound.zero_rtt_handshake = $zerortt
        $tls = [ordered]@{ enabled = $true; server_name = $sni; insecure = $insecure }
        if ($alpn) { $tls.alpn = @($alpn) }
        $outbound.tls = $tls
    }
    "anytls" {
        $outbound.password = $password
        $outbound.tls = @{
            enabled     = $true
            server_name = $sni
            insecure    = $insecure
            utls        = @{ enabled = $true; fingerprint = $fp }
        }
    }
    "socks" {
        if ($username) { $outbound.username = $username }
        if ($password2) { $outbound.password = $password2 }
        $outbound.version = $socksver
    }
}

$config = [ordered]@{
    log       = @{ level = "warn" }
    inbounds  = @(
        @{ type = "socks"; tag = "socks-in"; listen = "127.0.0.1"; listen_port = 1080 },
        @{ type = "http"; tag = "http-in"; listen = "127.0.0.1"; listen_port = 1081 }
    )
    outbounds = @($outbound)
}

$cfgPath = Join-Path $workDir "sing-box-config.json"
$json = $config | ConvertTo-Json -Depth 10
[System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
try {
    $acct = if ($env:USERNAME) { $env:USERNAME } else { "$env:USERDOMAIN\$env:USERNAME" }
    & icacls.exe $cfgPath /inheritance:r /grant:r "${acct}:(R,W)" | Out-Null
} catch {
    Write-Host "[WARN] 收紧配置文件权限失败（不影响运行）"
}
Write-Host "[INFO] 已生成 sing-box 配置"

# ---------------- 启动 sing-box 并检测 ----------------
Get-Process sing-box -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

$logPath = Join-Path $workDir "sing-box.log"
$errPath = Join-Path $workDir "sing-box.err"
$proc = Start-Process -FilePath $exePath -ArgumentList @("run", "-c", $cfgPath) `
    -RedirectStandardOutput $logPath -RedirectStandardError $errPath `
    -WindowStyle Hidden -PassThru

$listening = $false
for ($i = 0; $i -lt 16; $i++) {
    if ($proc.HasExited) { break }
    if (Test-LocalPort 1080 300) { $listening = $true; break }
    Start-Sleep -Milliseconds 500
}

if ($proc.HasExited -or -not $listening) {
    Write-Host "[ERROR] sing-box 启动失败或本地端口未监听:"
    if (Test-Path $logPath) { Get-Content $logPath -ErrorAction SilentlyContinue | Select-Object -Last 20 | ForEach-Object { Write-Host $_ } }
    if (Test-Path $errPath) { Get-Content $errPath -ErrorAction SilentlyContinue | Select-Object -Last 20 | ForEach-Object { Write-Host $_ } }
    Fail-Proxy "sing-box 启动失败"
}

$proxyOk = $false
for ($i = 1; $i -le 3; $i++) {
    $out = & curl.exe -fsS -x "socks5://127.0.0.1:1080" --max-time 15 "https://api.ipify.org" 2>$null
    if ($LASTEXITCODE -eq 0 -and $out) {
        Write-Host "[INFO] 代理可用, 出口 IP: $out"
        Write-EnvLine "IS_PROXY=true"
        Write-EnvLine "PROXY_SERVER=socks5://127.0.0.1:1080"
        $proxyOk = $true
        break
    }
    Write-Host "[WARN] 代理检测失败 ($i/3)..."
    Start-Sleep -Seconds 2
}

if ($proxyOk) {
    exit 0
}

Write-Host "[ERROR] 代理不可用，回退为直连"
if (Test-Path $logPath) { Get-Content $logPath -ErrorAction SilentlyContinue | Select-Object -Last 20 | ForEach-Object { Write-Host $_ } }
if (Test-Path $errPath) { Get-Content $errPath -ErrorAction SilentlyContinue | Select-Object -Last 20 | ForEach-Object { Write-Host $_ } }
Get-Process sing-box -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Fail-Proxy "代理不可用"
