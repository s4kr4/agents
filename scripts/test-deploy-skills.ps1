# Run with: pwsh -NoProfile -File scripts/test-deploy-skills.ps1
param(
    [string]$Target = (Join-Path $PSScriptRoot 'deploy-skills.ps1')
)

$ErrorActionPreference = 'Stop'
$realHome = [IO.Path]::GetFullPath($HOME).TrimEnd('\')
$realRepo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')).TrimEnd('\')
$work = Join-Path ([IO.Path]::GetTempPath()) ('deploy-skills-test-' + [guid]::NewGuid().ToString('N'))
$workFull = [IO.Path]::GetFullPath($work).TrimEnd('\')
if ($workFull.StartsWith($realRepo + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $workFull.StartsWith((Join-Path $realHome '.claude\skills') + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $workFull.StartsWith((Join-Path $realHome '.codex\skills') + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $workFull.StartsWith((Join-Path $realHome '.claude\agents') + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $workFull.StartsWith((Join-Path $realHome '.claude\rules') + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw "FATAL: test area inside a real path: $workFull"
}
$failures = 0

function Assert-Isolated([string]$homePath, [string]$repoPath) {
    $root = [IO.Path]::GetFullPath($work).TrimEnd('\') + '\'
    foreach ($path in @($homePath, $repoPath)) {
        $full = [IO.Path]::GetFullPath($path).TrimEnd('\')
        if (-not $full.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
            throw "FATAL: fixture outside test area: $full"
        }
        if ($full -eq $realHome -or $full -eq $realRepo) {
            throw "FATAL: fixture matches a real path: $full"
        }
    }
}

function Snapshot-Entries([string]$dir) {
    if (-not (Test-Path -LiteralPath $dir)) { return @() }
    @(Get-ChildItem -LiteralPath $dir -Force | ForEach-Object {
        '{0}|{1}|{2}' -f $_.Name, $_.Attributes, ($_.Target -join ',')
    } | Sort-Object)
}

function Snapshot-Tree([string]$dir) {
    if (-not (Test-Path -LiteralPath $dir)) { return '' }
    $root = [IO.Path]::GetFullPath($dir).TrimEnd('\')
    @(Get-ChildItem -LiteralPath $dir -Force -Recurse | ForEach-Object {
        $content = if ($_.PSIsContainer) { '' } else { (Get-Content -LiteralPath $_.FullName -Raw) }
        '{0}|{1}' -f $_.FullName.Substring($root.Length), $content
    } | Sort-Object) -join "`n"
}

function Assert-True([bool]$condition, [string]$message) {
    if ($condition) { return }
    $script:failures++
    Write-Host "  FAIL: $message"
}

function Assert-Link([string]$link, [string]$target) {
    $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    Assert-True ($null -ne $item) "missing: $link"
    if ($null -eq $item) { return }
    $isLink = [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
    Assert-True $isLink "not a directory link: $link"
    if (-not $isLink) { return }
    Assert-True (([IO.Path]::GetFullPath($item.Target)) -eq [IO.Path]::GetFullPath($target)) "wrong target: $link"
}

function Assert-Junction([string]$link, [string]$target) {
    Assert-Link $link $target
    $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Assert-True ($item.LinkType -eq 'Junction') "not a junction: $link"
    }
}

function Get-Backups([string]$path) {
    $parent = Split-Path $path
    $leaf = Split-Path -Leaf $path
    if (-not (Test-Path -LiteralPath $parent)) { return @() }
    @(Get-ChildItem -LiteralPath $parent -Force | Where-Object { $_.Name -eq "$leaf.backup" -or $_.Name -like "$leaf.backup.*" })
}

# HOME の .claude 直下は Claude Code 自身が随時書き換えるため、agents / rules とその退避先だけを比べる
function Snapshot-ConfigEntries([string]$root) {
    $claude = Join-Path $root '.claude'
    @(
        Snapshot-Entries $claude | Where-Object { $_ -match '^(agents|rules)(\.backup(\.\d+)?)?\|' }
        Snapshot-Entries (Join-Path $claude 'agents')
        Snapshot-Entries (Join-Path $claude 'rules')
    )
}

function New-Fixture([string]$name) {
    $repo = Join-Path $work "$name-repo"
    $homePath = Join-Path $work "$name-home"
    Assert-Isolated $homePath $repo
    New-Item -ItemType Directory -Path $repo, $homePath | Out-Null
    foreach ($app in @('.claude', '.codex')) {
        $skill = Join-Path $repo "$app/skills/with space"
        New-Item -ItemType Directory -Path $skill -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $skill 'SKILL.md') -Value 'fixture'
        $notSkill = Join-Path $repo "$app/skills/without-skill"
        New-Item -ItemType Directory -Path $notSkill -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $notSkill 'README.md') -Value 'fixture'
        $local = Join-Path $homePath "$app/skills/local-only"
        New-Item -ItemType Directory -Path $local -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $local 'SKILL.md') -Value 'local'
    }
    foreach ($config in @('agents', 'rules')) {
        $dir = Join-Path $repo ".claude/$config"
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $dir "fixture-$config.md") -Value "repo $config"
    }
    return @{ Repo = $repo; Home = $homePath }
}

function Invoke-DeployWithJunctionFault($fixture, [string]$leaf) {
    $marker = Join-Path $work ('junction-fault-' + [guid]::NewGuid().ToString('N') + '.txt')
    $savedTarget = $script:Target
    $oldInjectedTarget = $env:DEPLOY_SKILLS_TARGET
    $oldMarker = $env:DEPLOY_SKILLS_INJECTION_MARKER
    $oldLeaf = $env:DEPLOY_SKILLS_INJECTION_LEAF
    try {
        $script:Target = $script:faultWrapper
        $env:DEPLOY_SKILLS_TARGET = $savedTarget
        $env:DEPLOY_SKILLS_INJECTION_MARKER = $marker
        $env:DEPLOY_SKILLS_INJECTION_LEAF = $leaf
        $result = Invoke-Deploy $fixture
    } finally {
        $script:Target = $savedTarget
        $env:DEPLOY_SKILLS_TARGET = $oldInjectedTarget
        $env:DEPLOY_SKILLS_INJECTION_MARKER = $oldMarker
        $env:DEPLOY_SKILLS_INJECTION_LEAF = $oldLeaf
    }
    return @{ Result = $result; Marker = $marker }
}

function Invoke-Deploy($fixture) {
    Assert-Isolated $fixture.Home $fixture.Repo
    $oldRepo = $env:AGENTSPATH
    $oldHome = $env:USERPROFILE
    try {
        $env:AGENTSPATH = $fixture.Repo
        $env:USERPROFILE = $fixture.Home
        $output = & pwsh -NoProfile -File $Target -RepositoryRoot $fixture.Repo -UserHome $fixture.Home *>&1 | Out-String
        if ($LASTEXITCODE -ne 0) { Write-Host ($output -split "`n" | Select-Object -First 1) }
        return $LASTEXITCODE
    } finally {
        $env:AGENTSPATH = $oldRepo
        $env:USERPROFILE = $oldHome
    }
}

$homeBefore = @(
    Snapshot-Entries (Join-Path $realHome '.claude/skills')
    Snapshot-Entries (Join-Path $realHome '.codex/skills')
    Snapshot-ConfigEntries $realHome
) -join "`n"
$repoBefore = @(
    Snapshot-Entries (Join-Path $realRepo '.claude/skills')
    Snapshot-Entries (Join-Path $realRepo '.codex/skills')
    Snapshot-ConfigEntries $realRepo
) -join "`n"
$homeConfigBefore = @(Snapshot-ConfigEntries $realHome)
$repoConfigBefore = @(Snapshot-ConfigEntries $realRepo)

try {
    if ($homeConfigBefore.Count -eq 0) { throw 'FATAL: real home .claude/agents and .claude/rules snapshot is empty' }
    if ($repoConfigBefore.Count -eq 0) { throw 'FATAL: real repo .claude/agents and .claude/rules snapshot is empty' }
    New-Item -ItemType Directory -Path $work | Out-Null
    $faultWrapper = Join-Path $work 'fail-junction.ps1'
    # 名前が DEPLOY_SKILLS_INJECTION_LEAF と一致するジャンクションの作成だけを失敗させ、作成しようとしたパスを記録する
    Set-Content -LiteralPath $faultWrapper -Value @'
param($RepositoryRoot, $UserHome)
$ErrorActionPreference = 'Stop'
function New-Item {
    param([string]$ItemType, [string]$Path, [string]$Name, [string]$Target, [object]$Value, [switch]$Force)
    $full = if ($Name) { Join-Path $Path $Name } else { $Path }
    if ($ItemType -eq 'Junction' -and (Split-Path -Leaf $full.TrimEnd('\', '/')) -eq $env:DEPLOY_SKILLS_INJECTION_LEAF) {
        Set-Content -LiteralPath $env:DEPLOY_SKILLS_INJECTION_MARKER -Value $full
        throw 'Injected Junction creation failure'
    }
    Microsoft.PowerShell.Management\New-Item @PSBoundParameters
}
& $env:DEPLOY_SKILLS_TARGET -RepositoryRoot $RepositoryRoot -UserHome $UserHome
'@
    $probe = Join-Path $work 'probe.ps1'
    Set-Content -LiteralPath $probe -Value 'param($RepositoryRoot, $UserHome); if (-not (Test-Path -LiteralPath $RepositoryRoot) -or -not (Test-Path -LiteralPath $UserHome)) { exit 3 }; exit 0'
    $probeFixture = New-Fixture 'probe'
    $savedTarget = $Target
    $Target = $probe
    try { Assert-True ((Invoke-Deploy $probeFixture) -eq 0) 'isolated child process did not run' }
    finally { $Target = $savedTarget }
    $passFixture = New-Fixture 'fault-passthrough'
    $passFault = Invoke-DeployWithJunctionFault $passFixture 'no-such-leaf'
    Assert-True ($passFault.Result -eq 0) 'fault wrapper broke a deploy without matching junctions'
    Assert-True (-not (Test-Path -LiteralPath $passFault.Marker)) 'fault wrapper injected a failure for a non-matching junction'
    Assert-Link (Join-Path $passFixture.Home '.claude/skills/with space') (Join-Path $passFixture.Repo '.claude/skills/with space')

    Write-Host '== SKILL.md が直下にある Claude と Codex の skill だけを個別に配置する'
    $fixture = New-Fixture 'basic'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'deploy failed'
    foreach ($app in @('.claude', '.codex')) {
        $source = Join-Path $fixture.Repo "$app/skills/with space"
        $dest = Join-Path $fixture.Home "$app/skills/with space"
        Assert-Link $dest $source
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.Home "$app/skills/without-skill"))) 'non-skill was deployed'
        Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Home "$app/skills/local-only/SKILL.md")) 'local skill was lost'
    }

    Write-Host '== 再実行しても既存リンクとローカル skill を保持する'
    $before = @(Snapshot-Entries (Join-Path $fixture.Home '.claude/skills')) -join "`n"
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'second deploy failed'
    Assert-True ($before -eq (@(Snapshot-Entries (Join-Path $fixture.Home '.claude/skills')) -join "`n")) 'second deploy changed entries'

    Write-Host '== 既存の実ディレクトリはバックアップしてからリンクを配置する'
    $fixture = New-Fixture 'collision'
    $collision = Join-Path $fixture.Home '.claude/skills/with space'
    New-Item -ItemType Directory -Path $collision | Out-Null
    Set-Content -LiteralPath (Join-Path $collision 'personal.txt') -Value 'keep'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'collision deploy failed'
    Assert-Link $collision (Join-Path $fixture.Repo '.claude/skills/with space')
    $backup = @(Get-ChildItem -LiteralPath (Split-Path $collision) -Force | Where-Object { $_.Name -like 'with space.backup*' })
    Assert-True ($backup.Count -eq 1) 'collision backup missing'
    if ($backup.Count -eq 1) { Assert-True (Test-Path -LiteralPath (Join-Path $backup[0].FullName 'personal.txt')) 'backup lost its file' }

    Write-Host '== 親 skills が通常ファイルのとき、内容を残して明示エラーで停止する'
    $fixture = New-Fixture 'file-parent'
    $skillsPath = Join-Path $fixture.Home '.claude/skills'
    Move-Item -LiteralPath $skillsPath -Destination "$skillsPath.fixture"
    Set-Content -LiteralPath $skillsPath -Value 'personal skills file'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -ne 0) 'file parent was accepted'
    Assert-True (Test-Path -LiteralPath $skillsPath -PathType Leaf) 'file parent was replaced'
    if (Test-Path -LiteralPath $skillsPath -PathType Leaf) {
        Assert-True ((Get-Content -LiteralPath $skillsPath -Raw).Trim() -eq 'personal skills file') 'file parent content changed'
    }
    $fileBackups = @(Get-ChildItem -LiteralPath (Split-Path $skillsPath) -Force | Where-Object { $_.Name -like 'skills.backup*' })
    Assert-True ($fileBackups.Count -eq 0) 'file parent was moved to backup'

    Write-Host '== リンク作成に失敗したとき、既存 skill の元パスと内容を復元する'
    $fixture = New-Fixture 'collision-failure'
    $collision = Join-Path $fixture.Home '.claude/skills/with space'
    New-Item -ItemType Directory -Path $collision | Out-Null
    Set-Content -LiteralPath (Join-Path $collision 'personal.txt') -Value 'keep-on-failure'
    $fault = Invoke-DeployWithJunctionFault $fixture 'with space'
    Assert-True (Test-Path -LiteralPath $fault.Marker -PathType Leaf) 'Junction failure was not injected'
    Assert-True ($fault.Result -ne 0) 'Junction failure did not fail deploy'
    $entry = Get-Item -LiteralPath $collision -Force -ErrorAction SilentlyContinue
    Assert-True ($null -ne $entry) 'original skill path was not restored'
    if ($null -ne $entry) {
        Assert-True (-not [bool]($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) 'restored skill is a link'
    }
    $personal = Join-Path $collision 'personal.txt'
    Assert-True (Test-Path -LiteralPath $personal -PathType Leaf) 'original skill content was not restored'
    if (Test-Path -LiteralPath $personal -PathType Leaf) {
        Assert-True ((Get-Content -LiteralPath $personal -Raw).Trim() -eq 'keep-on-failure') 'restored skill content changed'
    }

    Write-Host '== ソースから消えた skill の旧リンクを退避し、ローカル skill は保持する'
    $fixture = New-Fixture 'stale'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'initial stale setup failed'
    $source = Join-Path $fixture.Repo '.codex/skills/with space'
    Move-Item -LiteralPath $source -Destination "$source.old"
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'stale cleanup deploy failed'
    $staleEntry = @(Get-ChildItem -LiteralPath (Join-Path $fixture.Home '.codex/skills') -Force | Where-Object Name -eq 'with space')
    Assert-True ($staleEntry.Count -eq 0) 'stale link was retained'
    Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Home '.codex/skills/local-only/SKILL.md')) 'local skill was lost on cleanup'

    Write-Host '== ソース側の skills が無い場合は既存の配置先を保持する'
    $fixture = New-Fixture 'missing'
    Move-Item -LiteralPath (Join-Path $fixture.Repo '.codex/skills') -Destination (Join-Path $fixture.Repo '.codex/skills.old')
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'missing source deploy failed'
    Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Home '.codex/skills/local-only/SKILL.md')) 'destination was modified for missing source'

    Write-Host '== 配置先の skills がリンクのとき、何も変更せずにエラーで停止する'
    $fixture = New-Fixture 'linked-parent'
    $skillsPath = Join-Path $fixture.Home '.claude/skills'
    $linkedTarget = Join-Path $work 'linked-parent-target'
    Assert-Isolated $linkedTarget $fixture.Repo
    Move-Item -LiteralPath $skillsPath -Destination $linkedTarget
    New-Item -ItemType Junction -Path $skillsPath -Target $linkedTarget | Out-Null
    $targetBefore = Snapshot-Tree $linkedTarget
    Assert-True ($targetBefore -like '*local-only*') 'linked parent fixture is empty'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -ne 0) 'linked parent was accepted'
    Assert-True ($targetBefore -eq (Snapshot-Tree $linkedTarget)) 'linked parent target changed'
    $linkBackups = @(Get-ChildItem -LiteralPath (Split-Path $skillsPath) -Force | Where-Object { $_.Name -like 'skills.backup*' })
    Assert-True ($linkBackups.Count -eq 0) 'linked parent was moved to backup'
    Assert-Link $skillsPath $linkedTarget

    Write-Host '== リポジトリ外を指すローカル skill のリンクは、再実行後も同じ名前・同じリンク先のまま保持する'
    $fixture = New-Fixture 'external-link'
    $external = Join-Path $work 'external-link-outside'
    Assert-Isolated $external $fixture.Repo
    $localLinks = @(
        @{ Name = 'external-only'; Label = 'name absent from repository' }
        @{ Name = 'without-skill'; Label = 'name present in repository' }
    )
    foreach ($local in $localLinks) {
        $local.Target = Join-Path $external $local.Name
        $local.Link = Join-Path $fixture.Home ".claude/skills/$($local.Name)"
        New-Item -ItemType Directory -Path $local.Target -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $local.Target 'SKILL.md') -Value 'external'
        New-Item -ItemType Junction -Path $local.Link -Target $local.Target | Out-Null
    }
    Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Repo '.claude/skills/without-skill') -PathType Container) 'repository lacks same-name fixture'
    foreach ($run in 1..2) {
        $result = Invoke-Deploy $fixture
        Assert-True ($result -eq 0) "deploy $run failed with external links"
        foreach ($local in $localLinks) {
            Assert-Link $local.Link $local.Target
            $moved = @(Get-ChildItem -LiteralPath (Split-Path $local.Link) -Force | Where-Object { $_.Name -like "$($local.Name).backup*" })
            Assert-True ($moved.Count -eq 0) "external link was moved to backup on run ${run}: $($local.Label)"
        }
    }

    Write-Host '== 退避先 .backup が既にあるとき、新しい退避は .backup.1 に入り、既存の .backup は入れ子にならず変わらない'
    $fixture = New-Fixture 'backup-exists'
    $collision = Join-Path $fixture.Home '.claude/skills/with space'
    New-Item -ItemType Directory -Path $collision | Out-Null
    Set-Content -LiteralPath (Join-Path $collision 'personal.txt') -Value 'current'
    $oldBackup = "$collision.backup"
    New-Item -ItemType Directory -Path $oldBackup | Out-Null
    Set-Content -LiteralPath (Join-Path $oldBackup 'previous.txt') -Value 'previous'
    $oldBefore = Snapshot-Tree $oldBackup
    Assert-True ($oldBefore -like '*previous.txt*') 'existing backup fixture is empty'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'deploy failed with existing backup'
    Assert-Link $collision (Join-Path $fixture.Repo '.claude/skills/with space')
    $newPersonal = Join-Path "$collision.backup.1" 'personal.txt'
    Assert-True (Test-Path -LiteralPath $newPersonal -PathType Leaf) 'new backup is not in .backup.1'
    if (Test-Path -LiteralPath $newPersonal -PathType Leaf) {
        Assert-True ((Get-Content -LiteralPath $newPersonal -Raw).Trim() -eq 'current') 'new backup content changed'
    }
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $oldBackup 'with space'))) 'new backup was nested in existing backup'
    Assert-True ($oldBefore -eq (Snapshot-Tree $oldBackup)) 'existing backup changed'

    $configs = @('agents', 'rules')

    Write-Host '== リポジトリの .claude/agents と .claude/rules は、HOME の .claude/agents と .claude/rules にディレクトリごとジャンクションとして配置される'
    # HOME の .claude がある場合と、.claude が無くリポジトリ側に skills も無い（skill の配置が親を作らない）場合
    $fixture = New-Fixture 'config-fresh'
    $noParent = New-Fixture 'config-no-parent'
    Move-Item -LiteralPath (Join-Path $noParent.Home '.claude') -Destination (Join-Path $noParent.Home 'claude-moved')
    Move-Item -LiteralPath (Join-Path $noParent.Repo '.claude/skills') -Destination (Join-Path $noParent.Repo '.claude/skills.old')
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $noParent.Home '.claude'))) 'no-parent fixture still has .claude'
    foreach ($case in @(@{ Fixture = $fixture; Label = 'with .claude' }, @{ Fixture = $noParent; Label = 'without .claude' })) {
        $result = Invoke-Deploy $case.Fixture
        Assert-True ($result -eq 0) "config deploy failed: $($case.Label)"
        foreach ($config in $configs) {
            $dest = Join-Path $case.Fixture.Home ".claude/$config"
            Assert-Junction $dest (Join-Path $case.Fixture.Repo ".claude/$config")
            $viaLink = Join-Path $dest "fixture-$config.md"
            Assert-True (Test-Path -LiteralPath $viaLink -PathType Leaf) "repo $config content not reachable via link: $($case.Label)"
            if (Test-Path -LiteralPath $viaLink -PathType Leaf) {
                Assert-True ((Get-Content -LiteralPath $viaLink -Raw).Trim() -eq "repo $config") "repo $config content differs via link: $($case.Label)"
            }
            Assert-True ((Get-Backups $dest).Count -eq 0) "backup created for absent ${config}: $($case.Label)"
        }
    }
    $parent = Get-Item -LiteralPath (Join-Path $noParent.Home '.claude') -Force -ErrorAction SilentlyContinue
    Assert-True ($null -ne $parent -and $parent.PSIsContainer -and -not [bool]($parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) 'HOME .claude was not created as a real directory'

    Write-Host '== 再実行しても、正しいジャンクションはそのまま保持され、.backup は作られない'
    $before = @(Snapshot-ConfigEntries $fixture.Home) -join "`n"
    Assert-True ($before -like '*agents|*' -and $before -like '*rules|*') 'config snapshot before rerun is empty'
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config rerun failed'
    Assert-True ($before -eq (@(Snapshot-ConfigEntries $fixture.Home) -join "`n")) 'config rerun changed entries'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        Assert-True ((Get-Backups $dest).Count -eq 0) "rerun created a backup for $config"
    }

    Write-Host '== HOME 側が実ディレクトリのとき、agents.backup（rules も同様）へ中身ごと退避してからジャンクションを配置する。退避先に元のファイルと内容が残る'
    $fixture = New-Fixture 'config-real-dir'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        New-Item -ItemType Directory -Path $dest | Out-Null
        Set-Content -LiteralPath (Join-Path $dest 'personal.md') -Value "keep $config"
    }
    $repoTreeBefore = @($configs | ForEach-Object { Snapshot-Tree (Join-Path $fixture.Repo ".claude/$_") }) -join "`n"
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config deploy failed over real directories'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        $backup = Get-Item -LiteralPath "$dest.backup" -Force -ErrorAction SilentlyContinue
        Assert-True ($null -ne $backup -and $backup.PSIsContainer -and -not [bool]($backup.Attributes -band [IO.FileAttributes]::ReparsePoint)) "$config.backup is not the original real directory"
        $kept = Join-Path "$dest.backup" 'personal.md'
        Assert-True (Test-Path -LiteralPath $kept -PathType Leaf) "$config.backup lost its file"
        if (Test-Path -LiteralPath $kept -PathType Leaf) {
            Assert-True ((Get-Content -LiteralPath $kept -Raw).Trim() -eq "keep $config") "$config.backup content changed"
        }
    }
    Assert-True ($repoTreeBefore -eq (@($configs | ForEach-Object { Snapshot-Tree (Join-Path $fixture.Repo ".claude/$_") }) -join "`n")) 'repository agents/rules changed'

    Write-Host '== HOME 側が別の場所を指すジャンクションのとき、そのリンク自体を退避してから正しいジャンクションを配置し、元のリンク先の中身は変更されない'
    $fixture = New-Fixture 'config-other-link'
    $others = @{}
    foreach ($config in $configs) {
        $other = Join-Path $work "config-other-link-target-$config"
        Assert-Isolated $other $fixture.Repo
        New-Item -ItemType Directory -Path $other | Out-Null
        Set-Content -LiteralPath (Join-Path $other 'other.md') -Value "other $config"
        New-Item -ItemType Junction -Path (Join-Path $fixture.Home ".claude/$config") -Target $other | Out-Null
        $others[$config] = @{ Path = $other; Before = (Snapshot-Tree $other) }
        Assert-True ($others[$config].Before -like '*other.md*') "other link target fixture is empty: $config"
    }
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config deploy failed over other junctions'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        Assert-Link "$dest.backup" $others[$config].Path
        Assert-True ($others[$config].Before -eq (Snapshot-Tree $others[$config].Path)) "other link target changed: $config"
    }

    Write-Host '== HOME 側が壊れたジャンクションのとき、そのリンク自体を退避してから正しいジャンクションを配置する'
    $fixture = New-Fixture 'config-broken-link'
    $missingTargets = @{}
    foreach ($config in $configs) {
        $gone = Join-Path $work "config-broken-link-target-$config"
        Assert-Isolated $gone $fixture.Repo
        New-Item -ItemType Directory -Path $gone | Out-Null
        New-Item -ItemType Junction -Path (Join-Path $fixture.Home ".claude/$config") -Target $gone | Out-Null
        Move-Item -LiteralPath $gone -Destination "$gone.discarded"
        $missingTargets[$config] = $gone
        Assert-True (-not (Test-Path -LiteralPath $gone)) "broken junction target still exists: $config"
        Assert-True ($null -ne (Get-Item -LiteralPath (Join-Path $fixture.Home ".claude/$config") -Force -ErrorAction SilentlyContinue)) "broken junction fixture is missing: $config"
    }
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config deploy failed over broken junctions'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        Assert-Link "$dest.backup" $missingTargets[$config]
    }

    Write-Host '== HOME 側が通常ファイルのとき、そのファイルを退避してからジャンクションを配置する'
    $fixture = New-Fixture 'config-file'
    foreach ($config in $configs) {
        Set-Content -LiteralPath (Join-Path $fixture.Home ".claude/$config") -Value "file $config"
    }
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config deploy failed over files'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        Assert-True (Test-Path -LiteralPath "$dest.backup" -PathType Leaf) "$config file was not backed up"
        if (Test-Path -LiteralPath "$dest.backup" -PathType Leaf) {
            Assert-True ((Get-Content -LiteralPath "$dest.backup" -Raw).Trim() -eq "file $config") "$config file backup content changed"
        }
    }

    Write-Host '== 退避先 .backup が既にあるとき、新しい退避は .backup.1 に入り、既存の .backup は変わらない'
    $fixture = New-Fixture 'config-backup-exists'
    $oldBackups = @{}
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        New-Item -ItemType Directory -Path $dest | Out-Null
        Set-Content -LiteralPath (Join-Path $dest 'current.md') -Value "current $config"
        New-Item -ItemType Directory -Path "$dest.backup" | Out-Null
        Set-Content -LiteralPath (Join-Path "$dest.backup" 'previous.md') -Value "previous $config"
        $oldBackups[$config] = Snapshot-Tree "$dest.backup"
        Assert-True ($oldBackups[$config] -like '*previous.md*') "existing $config backup fixture is empty"
    }
    $result = Invoke-Deploy $fixture
    Assert-True ($result -eq 0) 'config deploy failed with existing backup'
    foreach ($config in $configs) {
        $dest = Join-Path $fixture.Home ".claude/$config"
        Assert-Junction $dest (Join-Path $fixture.Repo ".claude/$config")
        $newCurrent = Join-Path "$dest.backup.1" 'current.md'
        Assert-True (Test-Path -LiteralPath $newCurrent -PathType Leaf) "new $config backup is not in .backup.1"
        if (Test-Path -LiteralPath $newCurrent -PathType Leaf) {
            Assert-True ((Get-Content -LiteralPath $newCurrent -Raw).Trim() -eq "current $config") "new $config backup content changed"
        }
        Assert-True ($oldBackups[$config] -eq (Snapshot-Tree "$dest.backup")) "existing $config backup changed"
    }

    Write-Host '== ジャンクション作成に失敗したとき、退避した元の agents ディレクトリが元のパス・内容のまま復元され、デプロイは非 0 で終了する'
    $fixture = New-Fixture 'config-failure'
    $dest = Join-Path $fixture.Home '.claude/agents'
    New-Item -ItemType Directory -Path $dest | Out-Null
    Set-Content -LiteralPath (Join-Path $dest 'personal.md') -Value 'keep-agents-on-failure'
    $fault = Invoke-DeployWithJunctionFault $fixture 'agents'
    Assert-True (Test-Path -LiteralPath $fault.Marker -PathType Leaf) 'agents Junction failure was not injected'
    if (Test-Path -LiteralPath $fault.Marker -PathType Leaf) {
        $attempted = (Get-Content -LiteralPath $fault.Marker -Raw).Trim()
        Assert-True ([IO.Path]::GetFullPath($attempted).TrimEnd('\') -eq [IO.Path]::GetFullPath($dest).TrimEnd('\')) "injected failure hit another path: $attempted"
    }
    Assert-True ($fault.Result -ne 0) 'agents Junction failure did not fail deploy'
    $entry = Get-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
    Assert-True ($null -ne $entry) 'original agents path was not restored'
    if ($null -ne $entry) {
        Assert-True ($entry.PSIsContainer -and -not [bool]($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) 'restored agents is not the original real directory'
    }
    $personal = Join-Path $dest 'personal.md'
    Assert-True (Test-Path -LiteralPath $personal -PathType Leaf) 'original agents content was not restored'
    if (Test-Path -LiteralPath $personal -PathType Leaf) {
        Assert-True ((Get-Content -LiteralPath $personal -Raw).Trim() -eq 'keep-agents-on-failure') 'restored agents content changed'
    }

    Write-Host '== リポジトリに .claude/agents（または rules）が無いとき、HOME 側の既存エントリは変更されず、デプロイは成功する'
    # agents が無い側は HOME に実ディレクトリ、rules が無い側は HOME に外部を指すジャンクションを置く
    $noAgents = New-Fixture 'config-missing-agents'
    Move-Item -LiteralPath (Join-Path $noAgents.Repo '.claude/agents') -Destination (Join-Path $noAgents.Repo '.claude/agents.old')
    $homeAgents = Join-Path $noAgents.Home '.claude/agents'
    New-Item -ItemType Directory -Path $homeAgents | Out-Null
    Set-Content -LiteralPath (Join-Path $homeAgents 'personal.md') -Value 'local agents'
    $noRules = New-Fixture 'config-missing-rules'
    Move-Item -LiteralPath (Join-Path $noRules.Repo '.claude/rules') -Destination (Join-Path $noRules.Repo '.claude/rules.old')
    $homeRules = Join-Path $noRules.Home '.claude/rules'
    $rulesTarget = Join-Path $work 'config-missing-rules-target'
    Assert-Isolated $rulesTarget $noRules.Repo
    New-Item -ItemType Directory -Path $rulesTarget | Out-Null
    Set-Content -LiteralPath (Join-Path $rulesTarget 'personal.md') -Value 'local rules'
    New-Item -ItemType Junction -Path $homeRules -Target $rulesTarget | Out-Null
    foreach ($case in @(
        @{ Fixture = $noAgents; Missing = 'agents'; Present = 'rules' }
        @{ Fixture = $noRules; Missing = 'rules'; Present = 'agents' }
    )) {
        $missingDest = Join-Path $case.Fixture.Home ".claude/$($case.Missing)"
        $entriesBefore = @(Snapshot-ConfigEntries $case.Fixture.Home | Where-Object { $_ -like "$($case.Missing)|*" -or $_ -like "$($case.Missing).backup*" }) -join "`n"
        $treeBefore = Snapshot-Tree $missingDest
        Assert-True ($entriesBefore -ne '' -and $treeBefore -like '*personal.md*') "missing-$($case.Missing) fixture is empty"
        $result = Invoke-Deploy $case.Fixture
        Assert-True ($result -eq 0) "deploy failed without repository $($case.Missing)"
        $entriesAfter = @(Snapshot-ConfigEntries $case.Fixture.Home | Where-Object { $_ -like "$($case.Missing)|*" -or $_ -like "$($case.Missing).backup*" }) -join "`n"
        Assert-True ($entriesBefore -eq $entriesAfter) "HOME $($case.Missing) entry changed without repository source"
        Assert-True ($treeBefore -eq (Snapshot-Tree $missingDest)) "HOME $($case.Missing) content changed without repository source"
        Assert-Junction (Join-Path $case.Fixture.Home ".claude/$($case.Present)") (Join-Path $case.Fixture.Repo ".claude/$($case.Present)")
    }
} finally {
    $homeAfter = @(
        Snapshot-Entries (Join-Path $realHome '.claude/skills')
        Snapshot-Entries (Join-Path $realHome '.codex/skills')
        Snapshot-ConfigEntries $realHome
    ) -join "`n"
    $repoAfter = @(
        Snapshot-Entries (Join-Path $realRepo '.claude/skills')
        Snapshot-Entries (Join-Path $realRepo '.codex/skills')
        Snapshot-ConfigEntries $realRepo
    ) -join "`n"
    Assert-True ($homeBefore -eq $homeAfter) 'real home entries changed'
    Assert-True ($repoBefore -eq $repoAfter) 'real repo entries changed'
    if (Test-Path -LiteralPath $work) { Move-Item -LiteralPath $work -Destination "$work.discarded" }
}

if ($failures -gt 0) { throw "$failures assertion(s) failed" }
Write-Host 'PASS: deploy-skills.ps1'
