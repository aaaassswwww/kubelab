[CmdletBinding()]
param(
    [ValidateRange(1, 32)]
    [int]$Concurrency = 16,
    [ValidateRange(1, 900)]
    [int]$DurationSeconds = 50,
    [string]$Context = 'minikube'
)

$ErrorActionPreference = 'Stop'
$kubectl = (Get-Command kubectl -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$clusterArgs = @('--context', $Context, '--namespace', 'kubelab')
$deployment = & $kubectl @clusterArgs get deployment store-product -o json
if ($LASTEXITCODE -ne 0) { throw 'Cannot read the store-product Deployment.' }
$product = $deployment | ConvertFrom-Json
if ($product.status.readyReplicas -lt 1) { throw 'Wait until store-product has a ready Pod.' }
$image = $product.spec.template.spec.containers[0].image
$name = 'product-load-' + [guid]::NewGuid().ToString('N').Substring(0, 10)
# Read a plain string. Windows PowerShell 5.1 can serialize Get-Content's file metadata into JSON.
$workload = [System.IO.File]::ReadAllText((Join-Path $PSScriptRoot 'product-load.py'))
$manifest = @{
    apiVersion = 'batch/v1'
    kind = 'Job'
    metadata = @{ name = $name; labels = @{ 'app.kubernetes.io/name' = 'product-load' } }
    spec = @{
        backoffLimit = 0
        activeDeadlineSeconds = $DurationSeconds + 90
        ttlSecondsAfterFinished = 120
        template = @{
            spec = @{
                restartPolicy = 'Never'
                automountServiceAccountToken = $false
                containers = @(@{
                    name = 'load'
                    image = $image
                    imagePullPolicy = 'IfNotPresent'
                    command = @('python', '-u', '-c')
                    args = @($workload, [string]$Concurrency, [string]$DurationSeconds, $name)
                    resources = @{ requests = @{ cpu = '50m'; memory = '32Mi' }; limits = @{ cpu = '1'; memory = '128Mi' } }
                })
            }
        }
    }
}

$created = $false
try {
    $manifest | ConvertTo-Json -Depth 12 -Compress | & $kubectl @clusterArgs create -f -
    if ($LASTEXITCODE -ne 0) { throw "Cannot create Job $name." }
    $created = $true
    $deadline = (Get-Date).AddSeconds(90)
    $podName = $null
    do {
        $pods = & $kubectl @clusterArgs get pods --selector "batch.kubernetes.io/job-name=$name" -o json
        if ($LASTEXITCODE -ne 0) { throw "Cannot find Pods for Job $name." }
        foreach ($pod in ($pods | ConvertFrom-Json).items) {
            $state = $pod.status.containerStatuses | Where-Object name -eq 'load' | Select-Object -ExpandProperty state
            if ($state.running -or $state.terminated) {
                $podName = $pod.metadata.name
                break
            }
            if ($pod.status.phase -eq 'Failed') {
                throw "Pod $($pod.metadata.name) failed before starting the load container."
            }
        }
        if (!$podName) { Start-Sleep -Seconds 1 }
    } while (!$podName -and (Get-Date) -lt $deadline)
    if (!$podName) { throw "The load container for Job $name did not start within 90 seconds." }
    & $kubectl @clusterArgs logs $podName --follow
    if ($LASTEXITCODE -ne 0) { throw "Cannot stream logs for Job $name." }
    & $kubectl @clusterArgs wait "job/$name" --for=condition=Complete --timeout=20s
    if ($LASTEXITCODE -ne 0) { throw "Job $name did not finish successfully." }
} finally {
    if ($created) {
        & $kubectl @clusterArgs delete "job/$name" --ignore-not-found --wait=false
        if ($LASTEXITCODE -ne 0) { Write-Warning "Cleanup failed for Job $name. Kubernetes will expire it after it finishes." }
    }
}
