# Strata on a satellite, compared with Ollama

How to run a model bigger than a satellite's GPU on
[Strata](https://github.com/JetBrains-Hardware/Strata), connect it to
FITT, and measure it against the model the satellite serves today on
Ollama: on the same machine, with the same `fitt eval e2e` run.

Written for a Windows satellite with a 12 GB NVIDIA card. The model in
the examples is Qwen4-35B-A3B, the one FITT measured on a 12 GB budget
([observed-issues, 2026-12-22](observed-issues.md)).

**Terms used below**

- **Satellite**: the machine with the GPU (quickstart Part B).
  **Hub**: the machine running the FITT gateway (Part A).
- **MoE (mixture of experts)**: a model that uses only a few of its
  "expert" sub-networks for each word. Qwen4-35B-A3B has 35B parameters
  and uses about 3B per word, so most of it can sit in system RAM and
  still run fast. This is the kind of model Strata is built for.
- **Strata**: an inference engine that keeps an MoE model's most-used
  experts on the GPU and moves the rest in from RAM as needed. JetBrains
  publishes builds of it for Windows and Linux.
- **Draft model (DFlash2)**: a small extra model that guesses a few
  words ahead, which the big model then checks. It speeds up writing.

## What you need

- On the satellite: Windows, an NVIDIA card with 12 GB or more, a recent
  driver (a 580-series driver ran this build; check yours with
  `nvidia-smi`), 32 GB of RAM, and about **60 GB of free disk**: 31 GB
  for the model and about 30 GB for the copy Strata converts it into.
- On the hub: a FITT version whose `fitt eval e2e` prints a `Timing:`
  line. If it doesn't, update the hub first (quickstart, "Updating the
  hub").
- Your current model working on the satellite's Ollama, bound to an
  alias on the hub. That's the baseline.

## Part 1: on the satellite

### 1. Free the GPU

Every megabyte Strata can't use is a little slower.

- Quit Ollama from the tray, or unload its model: `ollama stop <model>`.
- If the laptop can drive its screen from the integrated GPU (hybrid
  or Optimus mode in the BIOS or the vendor's tool), use that mode. A
  desktop with a browser open can hold 0.5-1 GiB of the NVIDIA card.
- Check where the hub's **embedding alias** points
  (`memory.embedding_alias` in its `config.yaml`). If it's this
  satellite's Ollama, FITT loads that small model onto this GPU during
  the run. Point it at another machine for the test, or note that it
  shared the GPU.

### 2. Make running out of VRAM an error

Windows doesn't fail when VRAM runs out: the driver quietly uses system
RAM and the model runs around ten times slower, with no message. In
NVIDIA Control Panel -> Manage 3D Settings -> Program Settings, add
`strata.exe` (after step 4, it's in the Strata folder) and set
**CUDA - Sysmem Fallback Policy** to **Prefer No Sysmem Fallback**.

### 3. Download Strata and check it

From JetBrains' release
[`junie-0385cd90c`](https://github.com/JetBrains-Hardware/Strata/releases/tag/junie-0385cd90c)
download these two files, then check each against the SHA-256 the
release notes list:

| File | SHA-256 |
|---|---|
| `strata-0385cd90c-bin-win-cuda-13.5-x64.zip` | `921a4a6843b70abed8c2f8f8aac4eb9bb077866e4b14bcf2d132391296e3faa0` |
| `cudart-strata-bin-win-cuda-13.5-x64.zip` | `95f0136e892f41b7c0647a318ee46af0d5a38d19d265cd689973cb00cf7f3f50` |

```powershell
cd $HOME\Downloads
Get-FileHash .\strata-0385cd90c-bin-win-cuda-13.5-x64.zip, .\cudart-strata-bin-win-cuda-13.5-x64.zip
```

A hash that doesn't match: delete the file and download it again.

A newer release works too; take its hashes from its own notes. Don't use
the one-line installer in Strata's README: it downloads a script from a
personal GitHub account and runs it straight away.

### 4. Unpack both into one folder

```powershell
Unblock-File .\strata-0385cd90c-bin-win-cuda-13.5-x64.zip, .\cudart-strata-bin-win-cuda-13.5-x64.zip
Expand-Archive .\strata-0385cd90c-bin-win-cuda-13.5-x64.zip -DestinationPath C:\strata
Expand-Archive .\cudart-strata-bin-win-cuda-13.5-x64.zip -DestinationPath C:\strata
```

`Unblock-File` stops Windows refusing to run the folder's launcher
script because it came from the internet. The folder holds its own
Python, so nothing else gets installed.

### 5. Download the model

The two parts of Unsloth's UD-Q3_K_XL build, into one folder:

```powershell
mkdir C:\models\qwen4
cd C:\models\qwen4
$base = 'https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-Q3_K_XL'
curl.exe -L -C - -o Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf "$base/Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf"
curl.exe -L -C - -o Qwen4-35B-A3B-UD-Q3_K_XL-00002-of-00002.gguf "$base/Qwen4-35B-A3B-UD-Q3_K_XL-00002-of-00002.gguf"
```

About 19.4 GB and 11.5 GB. `-C -` resumes a download that stopped.

### 6. Make an API key

```powershell
[Convert]::ToBase64String([System.Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
```

Keep it for step 7 and for the hub.

### 7. Start Strata

The address is the one the hub uses to reach this machine (quickstart
Step 11): its LAN IP or its tailnet `100.x.y.z` IP. Never `0.0.0.0`.

```powershell
cd C:\strata
$env:STRATA_API_KEY = '<key from step 6>'
.\run-strata.ps1 C:\models\qwen4\Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf `
  -DFlash2 -Tier 12gb --no-vision --ctx-size 16384 `
  -Host <this machine's address> -Port 8081
```

- `-DFlash2` downloads the draft model (about 0.8 GB) on the first start.
- `-Tier 12gb` is Strata's setting for a 12 GB card; use `16gb` on a
  16 GB card.
- `--ctx-size 16384` is the same window FITT's Ollama models get, so the
  comparison is fair.
- These option names come from the release notes. If the script rejects
  one, `.\run-strata.ps1 -h` lists what it takes.

The first start converts the model into Strata's format once (about
9 minutes on a test machine) and keeps the result in
`C:\models\qwen4\.strata-prepared`; later starts skip it. Leave the
window open: closing it stops the server.

### 8. Let only the hub in

As for Ollama in quickstart Step 9, in an admin PowerShell:

```powershell
New-NetFirewallRule -DisplayName "Strata from FITT hub" `
  -Direction Inbound -Protocol TCP -LocalPort 8081 `
  -RemoteAddress <hub-lan-ip>,<hub-tailnet-ip> -Action Allow
```

When Strata first listens on that address, Windows may ask whether to
let its program through the firewall. Either answer makes a rule for
that program: **Allow** admits everyone, and **Cancel** blocks it, which
also blocks the hub, since a block rule wins over an allow rule.
Afterwards remove whatever it made, so only the rule above applies:

```powershell
Get-NetFirewallApplicationFilter -Program '*\strata\*' |
  Get-NetFirewallRule | Format-Table DisplayName, Enabled, Action
Remove-NetFirewallRule -DisplayName "<each name from that list>"
```

## Part 2: on the hub

### 9. Check the hub can reach it

```bash
curl -H "Authorization: Bearer <key>" http://<satellite address>:8081/v1/models
curl -i http://<satellite address>:8081/v1/models
```

The first lists `qwen4-35b-a3b-ud-q3_k_xl`. The second must be refused:
that's the key doing its job.

### 10. Add the model and its key

In `$FITT_HOME/config.yaml`:

```yaml
aliases:
  fitt-qwen4-strata: satellite-qwen4-strata
models:
  - id: satellite-qwen4-strata
    backend: openai
    endpoint: http://<satellite address>:8081/v1
    model: qwen4-35b-a3b-ud-q3_k_xl
```

In `$FITT_HOME/secrets.yaml`:

```yaml
api_keys:
  satellite-qwen4-strata: <key from step 6>
```

`fitt eval e2e` reads the config itself, so the gateway needn't be
restarted for the test. Restart it (`docker compose restart gateway`)
only to use the alias in chat.

## Part 3: run the comparison

Both runs use the same 17 scenarios, 3 times each. Each takes from about
10 to 30 minutes.

### 11. Strata

With Strata running and Ollama's model unloaded:

```bash
docker compose exec gateway fitt eval e2e --dut fitt-qwen4-strata --samples 3
```

While it runs, watch Task Manager -> Performance -> GPU on the
satellite. **Shared GPU memory** should stay near 0; if it climbs, the
model is spilling out of VRAM and the run is measuring that.

### 12. Your current model on Ollama

Stop Strata (close its window), start Ollama, then:

```bash
docker compose exec gateway fitt eval e2e --dut <your current alias> --samples 3
```

For an Ollama model the command unloads other models and warms this one
first.

### 13. Read the two reports

Each run prints a summary and writes it to `$FITT_HOME/eval/e2e-<time>.md`,
with a `.json` beside it. Compare two lines:

- `Objective: N/M passed`: how many runs did the right thing. Runs marked
  inconclusive are left out of M.
- `Timing: ... median X s, p90 Y s ...`: how long a model call took. The
  median is the typical call; p90 is a slow one, and 90% of calls were
  at least that fast. The warm-up call is left out.

For reference, on a 24 GB server card held to 10.7 GiB free the numbers
were: Qwen4 on Strata 44 of 51 with a 2.8 s median call, gemma4:12b on
Ollama 48 of 51 with 8.5 s
([observed-issues, 2026-12-22](observed-issues.md)). A laptop's numbers
will differ, Strata's especially: it moves experts over PCIe, and that
link differs between machines.

## When something goes wrong

- **"OPENAI_API_KEY not set"** on the hub: the `api_keys` entry is
  missing or under the wrong id. It's keyed on the model's `id`, not the
  alias.
- **The hub times out**: the firewall rule doesn't list the address the
  hub's requests come from (its LAN IP or its tailnet IP), or Strata is
  bound to a different address than the hub uses.
- **"request exceeds the context window"** in a report: one prompt was
  over `--ctx-size`. Strata refuses rather than cut it short, and the
  report counts that run as inconclusive. A bigger `--ctx-size` needs
  more VRAM.
- **Strata stops right after starting**: the window shows why. Out of
  memory usually means something else holds VRAM (step 1).

## Cleaning up

- Close Strata's window.
- Remove the firewall rule:
  `Remove-NetFirewallRule -DisplayName "Strata from FITT hub"`.
- Delete `C:\models\qwen4` (both the model and `.strata-prepared`) and
  `C:\strata`.
- On the hub, remove the alias, the model entry and the `api_keys` entry.
