param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$Runner,
    [Parameter(Mandatory=$true)][string]$ReceiptRoot,
    [switch]$WithPytest
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not [IO.Path]::IsPathRooted($Python) -or -not [IO.Path]::IsPathRooted($Runner) -or
    -not [IO.Path]::IsPathRooted($ReceiptRoot)) { throw 'All paths must be absolute' }
if (Test-Path -LiteralPath $ReceiptRoot) { throw 'Receipt directory must be fresh' }
New-Item -ItemType Directory -Path $ReceiptRoot | Out-Null
$root = (Get-Location).Path
$env:PYTHONPATH = $root + [IO.Path]::PathSeparator + (Join-Path $root 'src') + [IO.Path]::PathSeparator + $env:PYTHONPATH

function Invoke-Guarded([string]$Name, [string[]]$ChildArgs) {
    $receipt = Join-Path $ReceiptRoot ($Name + '.receipt.json')
    # Windows PowerShell 5 can turn native stderr into terminating errors when
    # redirected. Always wait for the runner and inspect its finalized receipt.
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $Python $Runner --cwd $root --receipt $receipt --admission-wait 45 --timeout 900 -- $Python @ChildArgs *> (Join-Path $ReceiptRoot ($Name + '.runner.log'))
        $runnerExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
    }
    if (-not (Test-Path -LiteralPath $receipt)) { throw "missing receipt: $receipt" }
    $size = (Get-Item -LiteralPath $receipt).Length
    if ($size -eq 0 -or $size -gt 1MB) { throw "invalid receipt size: $receipt" }
    $record = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    if (-not $record.cleanup_verified -or $record.status -notin @('PASS','CHILD_FAILED')) { throw "untrusted receipt: $receipt" }
    if (($runnerExit -eq 0) -ne ($record.status -eq 'PASS')) { throw "runner/receipt disagreement: $receipt" }
    return $record
}

function Sorted-Ids($Ids) {
    [string[]]$values = @($Ids)
    [Array]::Sort($values, [StringComparer]::Ordinal)
    return $values -join "`n"
}

function Read-Result([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "missing result: $Path" }
    $size = (Get-Item -LiteralPath $Path).Length
    if ($size -eq 0 -or $size -gt 8MB) { throw "invalid result size: $Path" }
    return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
}

$fullPath = Join-Path $ReceiptRoot 'full-discovery.result.json'
$fullReceipt = Invoke-Guarded 'full-discovery' @('repro-drivers/shard_unittest.py','--pattern','test*.py','--discover-only','--result',$fullPath)
if ($fullReceipt.exit_code -ne 0) { throw 'Full discovery failed; inspect its receipt and logs' }
$full = Read-Result $fullPath
$patterns = @(Get-ChildItem -Path tests -Filter 'test*.py' -File -Recurse | Select-Object -ExpandProperty Name -Unique | Sort-Object)
if ($patterns.Count -eq 0) { throw 'No test files found' }
$total = @{ discovered=0; run=0; failures=0; errors=0; skips=0; zero_unittest=0 }
$allIds = [Collections.Generic.List[string]]::new()
$number = 0
foreach ($pattern in $patterns) {
    $number++
    $name = 'shard-' + $number
    $path = Join-Path $ReceiptRoot ($name + '.result.json')
    $record = Invoke-Guarded $name @('repro-drivers/shard_unittest.py','--pattern',$pattern,'--result',$path)
    if ($record.exit_code -notin @(0,5)) { throw "Failed shard $pattern; inspect its receipt and logs" }
    $shard = Read-Result $path
    foreach ($field in @('discovered','run','failures','errors','skips')) { $total[$field] += [int]$shard.counts.$field }
    if ($shard.counts.discovered -ne $shard.counts.run -or
        (Sorted-Ids $shard.discovered) -cne (Sorted-Ids $shard.started)) { throw "Incomplete shard: $pattern" }
    foreach ($id in $shard.discovered) { $allIds.Add($id) }
    if ($record.exit_code -eq 5) { $total.zero_unittest++ }
}
if ($full.counts.discovered -ne $total.discovered -or
    (Sorted-Ids $full.discovered) -cne (Sorted-Ids $allIds)) { throw 'Shards differ from full unittest discovery' }
$pytestStatus = 'not run'
if ($WithPytest) {
    foreach ($mode in @('collect','run')) {
        $arguments = if ($mode -eq 'collect') { @('-m','pytest','--collect-only','-q','tests') } else { @('-m','pytest','-q','tests') }
        $record = Invoke-Guarded ('pytest-' + $mode) $arguments
        if ($record.exit_code -ne 0) { throw "Pytest $mode failed; inspect its receipt and logs" }
    }
    $pytestStatus = 'collected and run; see receipts and logs for totals'
}
[pscustomobject]@{ shards=$patterns.Count; counts=$total; pytest=$pytestStatus } |
    ConvertTo-Json -Compress -WarningAction Stop | Set-Content -Encoding utf8 (Join-Path $ReceiptRoot 'summary.json')
if (-not $WithPytest) { Write-Warning 'Pytest was not run; function-style cases are not validated.' }
