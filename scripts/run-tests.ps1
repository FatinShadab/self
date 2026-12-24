param(
    [string]$Image = 'self-ci'
)

$ErrorActionPreference = 'Stop'
$env:SELF_BASE_MODEL = 'gpt-oss:120b'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Push-Location $repo
try {
    python "$PSScriptRoot/check_architecture_docs.py"
    if ($LASTEXITCODE -ne 0) { throw "Architecture documentation check failed with exit code $LASTEXITCODE." }

    python "$PSScriptRoot/check_docs_claims.py"
    if ($LASTEXITCODE -ne 0) { throw "Documentation claims check failed with exit code $LASTEXITCODE." }

    docker build --tag $Image .
    if ($LASTEXITCODE -ne 0) { throw "Docker image build failed with exit code $LASTEXITCODE." }

    # The Dockerfile supplies PYTHONPATH=/opt:/opt/agent for every suite.
    function Invoke-Suite([string]$Tests, [string[]]$Mounts = @()) {
        $mountArgs = @('--mount', "type=bind,source=$repo/docker-compose.yml,target=/opt/eval-compose.yml,readonly")
        foreach ($mount in $Mounts) { $mountArgs += @('--mount', $mount) }
        docker run --rm --network none --entrypoint python -e SELF_BASE_MODEL=gpt-oss:120b `
            @mountArgs $Image -m unittest discover -s $Tests -v
        if ($LASTEXITCODE -ne 0) { throw "Tests in $Tests failed with exit code $LASTEXITCODE." }
    }

    Invoke-Suite '/opt/agent/tests' @(
        "type=bind,source=$repo/config,target=/opt/config,readonly",
        "type=bind,source=$repo/scripts/egress_proxy.py,target=/opt/scripts/egress_proxy.py,readonly"
    )
    Invoke-Suite '/opt/agent/opencode/tests'
    Invoke-Suite '/opt/scripts/opencode'
    Invoke-Suite '/opt/agent/plugins/_template/tests'

    # Hidden eval definitions stay on the host and never enter the self image.
    Invoke-Suite '/opt/eval/tests' @("type=bind,source=$repo/eval,target=/opt/eval,readonly")
}
finally {
    Pop-Location
}
