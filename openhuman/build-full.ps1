$env:LIBCLANG_PATH = "D:\ProgramData\anaconda3\Lib\site-packages\clang\native"
$env:CARGO_BUILD_JOBS = "1"
$env:CARGO_BUILD_PIPELINES = "false"
$env:CMAKE_GENERATOR = "Visual Studio 16 2019"
$env:CMAKE_GENERATOR_PLATFORM = "x64"
$env:RUST_MIN_STACK = "134217728"
$logFile = "F:\oh-target\build-full-v7.log"
Set-Location "f:\untitled\evomap\.trae\inputM\openhuman"

# Phase 1: compile the lib crate (openhuman_core) only.
"=== PHASE 1: cargo build --lib ===" | Out-File -FilePath $logFile -Encoding utf8
cargo build --target-dir F:\oh-target --features "channel-matrix,browser-native,whatsapp-web,e2e-test-support" --lib *>&1 | Out-File -FilePath $logFile -Append -Encoding utf8
$exitCode = $LASTEXITCODE
"PHASE1_EXIT_CODE=$exitCode" | Out-File -FilePath $logFile -Append -Encoding utf8

if ($exitCode -ne 0) {
    "=== PHASE 1 FAILED, skipping Phase 2 ===" | Out-File -FilePath $logFile -Append -Encoding utf8
    "EXIT_CODE=$exitCode" | Out-File -FilePath $logFile -Append -Encoding utf8
    exit $exitCode
}

# Phase 2: compile the bin (openhuman-core), reusing the compiled lib.
"=== PHASE 2: cargo build --bin openhuman-core ===" | Out-File -FilePath $logFile -Append -Encoding utf8
cargo build --target-dir F:\oh-target --features "channel-matrix,browser-native,whatsapp-web,e2e-test-support" --bin openhuman-core *>&1 | Out-File -FilePath $logFile -Append -Encoding utf8
$exitCode = $LASTEXITCODE
"PHASE2_EXIT_CODE=$exitCode" | Out-File -FilePath $logFile -Append -Encoding utf8

"EXIT_CODE=$exitCode" | Out-File -FilePath $logFile -Append -Encoding utf8
