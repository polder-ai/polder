"""Tests for the memory-fit check (polder_sdk.model_fit) and ``profile fit``.

Everything is synthetic: reports are built here, the inventory and profiles are written to
tmp_path, and no probe or network call runs. Run with:

    uv run pytest packages/sdk/tests/test_model_fit.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from polder_sdk import profile as profile_mod
from polder_sdk.hardware import (
    CpuInfo,
    GpuInfo,
    HardwareReport,
    LlamaDevice,
    LlamaProbe,
    MemoryInfo,
)
from polder_sdk.model_fit import (
    ADVICE_GPU,
    ADVICE_MEMORY,
    DOES_NOT_FIT,
    FITS,
    MAX_CTX_SIZE,
    NO_MODELS_REASON,
    SKIPPED,
    FitAllowances,
    FitConfigError,
    GgufModel,
    MachineMemory,
    ModelInventory,
    check_fit,
    check_profile_fit,
    load_inventory,
    machine_memory,
)
from polder_sdk.profile import GIB, Profile, ProfileError

ALLOWANCES = FitAllowances(
    default_ctx_size=8192, server_overhead_gb=0.5, stack_gb=4.0, system_reserve_gb=3.0
)


def gguf(
    name: str,
    size_gb: float,
    per_token: int = 0,
    profiles: tuple[str, ...] = (),
    cpu_extra_gb: float = 0.0,
) -> GgufModel:
    return GgufModel(
        name=name,
        size_bytes=int(size_gb * GIB),
        context_bytes_per_token=per_token,
        profiles=profiles,
        cpu_extra_gb=cpu_extra_gb,
    )


def inventory(*models: GgufModel, allowances: FitAllowances = ALLOWANCES) -> ModelInventory:
    return ModelInventory(allowances=allowances, models=models)


def profile(
    backend: str = "cpu", ctx_size: int | None = None, profile_id: str = "test-profile"
) -> Profile:
    runtime: dict[str, object] = {"llama": {"backend": backend}}
    if ctx_size is not None:
        runtime["inference"] = {"model": "chat", "ctx_size": ctx_size}
    return Profile(id=profile_id, role="serving", runtime=runtime)


# One embedding model (1 GB) and one chat model (3 GB): llama = 4 + 2 x 0.5 = 5 GB, plus
# 4 + 3 = 7 GB of stack and system.
TWO_MODELS = inventory(gguf("embed", 1.0), gguf("chat", 3.0))


def test_cpu_profile_fits_when_memory_suffices():
    result = check_fit(profile(), TWO_MODELS, MachineMemory(16.0, None, False))

    assert result.status == FITS
    assert result.advice == ""
    assert result.message == (
        "the models of profile test-profile fit in this computer's memory "
        "(memory: 12.0 GB needed, 16.0 GB available)"
    )


def test_cpu_profile_does_not_fit_names_needed_and_available():
    result = check_fit(profile(), TWO_MODELS, MachineMemory(10.0, None, False))

    assert result.status == DOES_NOT_FIT
    assert result.message == (
        "the models of profile test-profile do not fit in this computer's memory "
        "(memory: 12.0 GB needed, 10.0 GB available)"
    )
    assert result.advice == ADVICE_MEMORY
    assert result.advice.startswith("the computer will move memory to disk")


def test_gpu_profile_does_not_fit_in_discrete_graphics_memory():
    # 64 GB of memory would hold everything; the 4 GB graphics card does not.
    result = check_fit(profile("vulkan"), TWO_MODELS, MachineMemory(64.0, 4.0, False))

    assert result.status == DOES_NOT_FIT
    pools = {pool.pool: pool for pool in result.pools}
    assert pools["graphics memory"].needed_gb == pytest.approx(5.0)
    # Discrete graphics memory is not counted twice: the computer's memory needs only the stack.
    assert pools["memory"].needed_gb == pytest.approx(7.0)
    assert result.message == (
        "the models of profile test-profile do not fit in this computer's graphics memory "
        "(graphics memory: 5.0 GB needed, 4.0 GB available; "
        "memory: 7.0 GB needed, 64.0 GB available)"
    )
    assert result.advice == ADVICE_GPU
    assert result.advice.startswith("llama.cpp keeps what does not fit on the processor")

    assert check_fit(profile("vulkan"), TWO_MODELS, MachineMemory(8.0, 6.0, False)).status == FITS


def test_unified_gpu_counts_models_in_memory_once():
    needed = {
        pool.pool: pool.needed_gb
        for pool in check_fit(profile("vulkan"), TWO_MODELS, MachineMemory(16.0, 16.0, True)).pools
    }
    # Once in the stack and system allowances, once in the models: 7 + 5, not 7 and not 7 + 10.
    assert needed == {"graphics memory": pytest.approx(5.0), "memory": pytest.approx(12.0)}

    assert check_fit(profile("vulkan"), TWO_MODELS, MachineMemory(12.0, 12.0, True)).status == FITS
    tight = check_fit(profile("vulkan"), TWO_MODELS, MachineMemory(11.0, 11.0, True))
    assert tight.status == DOES_NOT_FIT
    assert "this computer's memory (" in tight.message
    assert tight.advice == ADVICE_MEMORY


def test_llama_device_figure_wins_over_the_report():
    def report(device_bytes: int | None) -> HardwareReport:
        return HardwareReport(
            os="linux",
            platform="Linux",
            arch="x86_64",
            cpu=CpuInfo(name="Example CPU"),
            memory=MemoryInfo(visible_bytes=32 * GIB),
            gpus=[
                GpuInfo(
                    source="drm",
                    name="Example Radeon",
                    vendor="amd",
                    dedicated_memory_bytes=4 * GIB,
                    unified_memory=False,
                )
            ],
            llama=LlamaProbe(
                server_path="llama-server",
                returncode=0,
                devices=[
                    LlamaDevice(
                        id="Vulkan0",
                        backend="vulkan",
                        name="Example Radeon",
                        total_bytes=device_bytes,
                        unified_memory=False,
                    )
                ],
            ),
        )

    gpu_profile = profile("vulkan")
    with_device = machine_memory(report(24 * GIB), gpu_profile)
    without_figure = machine_memory(report(None), gpu_profile)

    assert with_device == MachineMemory(memory_gb=32.0, gpu_memory_gb=24.0, gpu_unified=False)
    assert without_figure.gpu_memory_gb == 4.0


def test_unknown_gpu_memory_is_skipped_without_warning():
    no_graphics_card = HardwareReport(
        os="linux",
        platform="Linux",
        memory=MemoryInfo(visible_bytes=32 * GIB),
    )
    machine = machine_memory(no_graphics_card, profile("vulkan"))
    assert machine.gpu_memory_gb is None

    result = check_fit(profile("vulkan"), TWO_MODELS, machine)

    assert result.status == SKIPPED
    assert result.advice == ""
    assert result.message == (
        "the memory check of profile test-profile was skipped: "
        "this computer's graphics memory is not known"
    )


def test_unknown_system_memory_is_skipped():
    result = check_fit(profile(), TWO_MODELS, MachineMemory(None, None, False))

    assert result.status == SKIPPED
    assert result.message == (
        "the memory check of profile test-profile was skipped: this computer's memory is not known"
    )
    assert result.to_dict()["pools"] == [
        {"pool": "memory", "needed_gb": 12.0, "available_gb": None}
    ]


def test_allowances_come_from_the_inventory(tmp_path):
    path = tmp_path / "models.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "memory_fit": {
                    "default_ctx_size": 4096,
                    "server_overhead_gb": 0.25,
                    "stack_gb": 1.0,
                    "system_reserve_gb": 0.5,
                },
                "models": [{"name": "m", "kind": "gguf", "size": 2 * GIB}],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_inventory(path)
    result = check_fit(profile(), loaded, MachineMemory(16.0, None, False))

    assert loaded.allowances.default_ctx_size == 4096
    # 2 GB file + 0.25 server + 1.0 stack + 0.5 system; not the numbers of ALLOWANCES.
    assert result.pools[0].needed_gb == pytest.approx(3.75)


def test_context_scales_with_inference_ctx_size():
    chat = gguf("chat", 3.0, per_token=147456)
    inv = inventory(chat)

    def needed(ctx_size: int | None) -> float:
        result = check_fit(profile(ctx_size=ctx_size), inv, MachineMemory(64.0, None, False))
        return result.pools[0].needed_gb

    base = 3.0 + 0.5 + 7.0
    assert needed(None) == pytest.approx(base + 8192 * 147456 / GIB)  # default_ctx_size
    assert needed(16384) == pytest.approx(base + 16384 * 147456 / GIB)
    assert needed(16384) - needed(8192) == pytest.approx(8192 * 147456 / GIB)


# TWO_MODELS, with 2 GB the CPU build takes on top for the chat model.
REPACKED = inventory(gguf("embed", 1.0), gguf("chat", 3.0, cpu_extra_gb=2.0))


def test_cpu_extra_memory_counts_on_the_processor():
    """Catches the weights that llama.cpp's CPU build repacks being left out (#496)."""
    fits = check_fit(profile(), REPACKED, MachineMemory(14.0, None, False))
    short = check_fit(profile(), REPACKED, MachineMemory(13.0, None, False))

    assert fits.pools[0].needed_gb == pytest.approx(12.0 + 2.0)
    assert fits.status == FITS
    assert short.status == DOES_NOT_FIT


@pytest.mark.parametrize("machine", [MachineMemory(16.0, 16.0, True), MachineMemory(8, 6, False)])
def test_cpu_extra_memory_does_not_count_on_a_gpu(machine):
    """Guard: a GPU backend does not repack, on unified and on discrete graphics memory."""
    assert check_fit(profile("vulkan"), REPACKED, machine) == check_fit(
        profile("vulkan"), TWO_MODELS, machine
    )


def test_models_follow_the_download_rule(tmp_path):
    path = tmp_path / "models.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "memory_fit": {
                    "default_ctx_size": 8192,
                    "server_overhead_gb": 0.5,
                    "stack_gb": 4.0,
                    "system_reserve_gb": 3.0,
                },
                "models": [
                    {"name": "for-everyone", "kind": "gguf", "size": GIB, "profiles": []},
                    {"name": "untagged", "kind": "gguf", "size": GIB},
                    {"name": "for-this", "kind": "gguf", "size": GIB, "profiles": ["test-profile"]},
                    {"name": "for-other", "kind": "gguf", "size": GIB, "profiles": ["other"]},
                    {"name": "in-process", "kind": "hf", "profiles": ["test-profile"]},
                    {"name": "classifier", "kind": "ollama", "profiles": ["test-profile"]},
                ],
            }
        ),
        encoding="utf-8",
    )

    result = check_fit(profile(), load_inventory(path), MachineMemory(64.0, None, False))

    assert result.models == ("for-everyone", "untagged", "for-this")
    # 3 GB of files + 3 servers x 0.5 + 7 GB; the other profile's entry adds nothing.
    assert result.pools[0].needed_gb == pytest.approx(11.5)


def test_gguf_without_size_is_a_config_error(tmp_path):
    fit_block = {
        "default_ctx_size": 8192,
        "server_overhead_gb": 0.5,
        "stack_gb": 4.0,
        "system_reserve_gb": 3.0,
    }
    path = tmp_path / "models.yaml"

    path.write_text(
        yaml.safe_dump({"memory_fit": fit_block, "models": [{"name": "big", "kind": "gguf"}]}),
        encoding="utf-8",
    )
    with pytest.raises(FitConfigError, match=r"big.*size"):
        load_inventory(path)

    path.write_text(yaml.safe_dump({"models": []}), encoding="utf-8")
    with pytest.raises(FitConfigError, match="memory_fit"):
        load_inventory(path)

    path.write_text(
        yaml.safe_dump({"memory_fit": {**fit_block, "stack_gb": -1}, "models": []}),
        encoding="utf-8",
    )
    with pytest.raises(FitConfigError, match="stack_gb"):
        load_inventory(path)

    path.write_text(
        yaml.safe_dump({"memory_fit": {**fit_block, "default_ctx_size": True}, "models": []}),
        encoding="utf-8",
    )
    with pytest.raises(FitConfigError, match="default_ctx_size"):
        load_inventory(path)


def _write_project(root: Path) -> None:
    (root / "profiles").mkdir()
    (root / "tools").mkdir()
    (root / "profiles" / "test-fit.yaml").write_text(
        yaml.safe_dump(
            {
                "profile": {
                    "id": "test-fit",
                    "role": "serving",
                    "inference": {"model": "chat", "ctx_size": 8192},
                    "llama": {"backend": "cpu"},
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "tools" / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "memory_fit": {
                    "default_ctx_size": 8192,
                    "server_overhead_gb": 0.5,
                    "stack_gb": 4.0,
                    "system_reserve_gb": 3.0,
                },
                "models": [
                    {"name": "embed", "kind": "gguf", "size": GIB},
                    {"name": "chat", "kind": "gguf", "size": 3 * GIB},
                ],
            }
        ),
        encoding="utf-8",
    )


def test_fit_cli_with_report_prints_json_and_exits_0(tmp_path, monkeypatch, capsys):
    _write_project(tmp_path)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    saved = tmp_path / "hardware.json"
    report = HardwareReport(
        os="linux", platform="Linux", memory=MemoryInfo(visible_bytes=int(10.0 * GIB))
    )
    saved.write_text(report.to_json(), encoding="utf-8")

    code = profile_mod.main(["fit", "test-fit", "--report", str(saved), "--json"])

    assert code == 0
    document = json.loads(capsys.readouterr().out)
    assert document == {
        "profile": "test-fit",
        "status": "does_not_fit",
        "message": (
            "the models of profile test-fit do not fit in this computer's memory "
            "(memory: 12.0 GB needed, 10.0 GB available)"
        ),
        "advice": ADVICE_MEMORY,
        "models": ["embed", "chat"],
        "pools": [{"pool": "memory", "needed_gb": 12.0, "available_gb": 10.0}],
        "reason": "",
    }

    assert profile_mod.main(["fit", "test-fit", "--report", str(saved)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed == [document["message"], ADVICE_MEMORY]


def test_fit_cli_refuses_an_id_that_leaves_the_profiles_folder(tmp_path, monkeypatch, capsys):
    _write_project(tmp_path)
    (tmp_path / "outside.yaml").write_text(
        yaml.safe_dump({"profile": {"id": "outside", "role": "serving"}}), encoding="utf-8"
    )
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    saved = tmp_path / "hardware.json"
    saved.write_text(HardwareReport(os="linux", platform="Linux").to_json(), encoding="utf-8")

    code = profile_mod.main(["fit", "../outside", "--report", str(saved), "--json"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "invalid profile id" in captured.err


# --- findings of the security review of #230 --------------------------------------------------

FIT_BLOCK = {
    "default_ctx_size": 8192,
    "server_overhead_gb": 0.5,
    "stack_gb": 4.0,
    "system_reserve_gb": 3.0,
}


def _inventory_file(tmp_path: Path, block: dict[str, object] | None = None, models=None) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "memory_fit": FIT_BLOCK if block is None else block,
                "models": [{"name": "m", "kind": "gguf", "size": GIB}]
                if models is None
                else models,
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "bad", [".nan", ".inf", "-.inf", "1.0e300", "10" + "0" * 400, "1000001"], ids=str
)
def test_allowances_must_be_finite_and_sane(tmp_path, bad):
    """Catches NaN or infinity (every comparison with them is false, so the verdict was `fits`)
    and a figure so large that the arithmetic overflows."""
    path = _inventory_file(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        "server_overhead_gb: 0.5", f"server_overhead_gb: {bad}"
    )
    path.write_text(text, encoding="utf-8")

    with pytest.raises(FitConfigError, match="server_overhead_gb"):
        load_inventory(path)


@pytest.mark.parametrize(
    ("where", "bad"),
    [
        ("default_ctx_size", 2**24 + 1),
        ("default_ctx_size", 10**400),
        ("size", 2**48 + 1),
        ("size", 10**400),
        ("context_bytes_per_token", 2**48 + 1),
        ("context_bytes_per_token", 10**400),
    ],
)
def test_whole_number_figures_have_an_upper_bound(tmp_path, where, bad):
    if where == "default_ctx_size":
        path = _inventory_file(tmp_path, {**FIT_BLOCK, "default_ctx_size": bad})
    else:
        entry = {"name": "m", "kind": "gguf", "size": GIB, "context_bytes_per_token": 1}
        path = _inventory_file(tmp_path, models=[{**entry, where: bad}])

    with pytest.raises(FitConfigError, match=where):
        load_inventory(path)


def test_cpu_extra_gb_is_read_from_the_inventory(tmp_path):
    entry = {"kind": "gguf", "size": GIB}
    path = _inventory_file(
        tmp_path,
        models=[
            {**entry, "name": "measured", "cpu_extra_gb": 3.6},
            {**entry, "name": "missing"},
            {**entry, "name": "empty", "cpu_extra_gb": None},
        ],
    )

    models = load_inventory(path).models

    assert {model.name: model.cpu_extra_gb for model in models} == {
        "measured": 3.6,
        "missing": 0.0,
        "empty": 0.0,
    }


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True, "x", 1e7], ids=str)
def test_cpu_extra_gb_must_be_finite_and_sane(tmp_path, bad):
    entry = {"name": "m", "kind": "gguf", "size": GIB, "cpu_extra_gb": bad}

    with pytest.raises(FitConfigError, match="cpu_extra_gb"):
        load_inventory(_inventory_file(tmp_path, models=[entry]))


def test_an_entry_without_kind_is_a_gguf_entry_as_for_the_download(tmp_path):
    """Catches the check ignoring an entry that tools/download-models.py downloads (it treats a
    missing `kind` as gguf), so its size is left out of the sum."""
    path = _inventory_file(tmp_path, models=[{"name": "no-kind", "size": 2 * GIB}])

    loaded = load_inventory(path)

    assert [model.name for model in loaded.models] == ["no-kind"]
    assert check_fit(profile(), loaded, MachineMemory(64.0, None, False)).pools[0].needed_gb == (
        pytest.approx(2.0 + 0.5 + 7.0)
    )
    path = _inventory_file(tmp_path, models=[{"name": "no-kind"}])
    with pytest.raises(FitConfigError, match=r"no-kind.*size"):
        load_inventory(path)
    padded = _inventory_file(tmp_path, models=[{"name": "padded", "kind": " gguf ", "size": GIB}])
    assert [model.name for model in load_inventory(padded).models] == ["padded"]


def test_a_profile_with_no_llama_cpp_model_is_skipped_not_fitting():
    """Catches `fits` for a profile whose models run on Ollama or in Hugging Face: nothing it
    runs was counted, so the check must not reassure."""
    nothing = inventory()
    result = check_fit(profile(), nothing, MachineMemory(16.0, None, False))

    assert result.status == SKIPPED
    assert result.reason == NO_MODELS_REASON
    assert result.models == ()
    assert result.message == (
        "the memory check of profile test-profile was skipped: it uses no llama.cpp models, "
        "and Ollama and Hugging Face models are not counted yet"
    )
    # Models of another profile do not count either, and unknown memory does not change the reason.
    elsewhere = inventory(gguf("other", 1.0, profiles=("other",)))
    assert (
        check_fit(profile(), elsewhere, MachineMemory(None, None, False)).reason == NO_MODELS_REASON
    )
    # With a model, an unknown figure keeps its own reason.
    unknown = check_fit(profile(), TWO_MODELS, MachineMemory(None, None, False))
    assert unknown.status == SKIPPED
    assert unknown.reason != NO_MODELS_REASON


@pytest.mark.parametrize("ctx", [MAX_CTX_SIZE + 1, 10**400])
def test_a_huge_ctx_size_is_a_config_error_not_an_overflow(ctx):
    """Catches OverflowError (float of a 400-digit integer) escaping from the arithmetic."""
    chat = gguf("chat", 3.0, per_token=147456)

    with pytest.raises(FitConfigError, match="ctx_size"):
        check_fit(profile(ctx_size=ctx), inventory(chat), MachineMemory(64.0, None, False))

    ok = check_fit(
        profile(ctx_size=MAX_CTX_SIZE), inventory(gguf("c", 1.0)), MachineMemory(64.0, None, False)
    )
    assert ok.status == FITS


def test_an_unreadable_inventory_is_a_config_error(tmp_path):
    """Catches a non-UTF-8 file, an integer of more than 4300 digits, and deep nesting
    escaping as UnicodeDecodeError, ValueError, or RecursionError."""
    path = tmp_path / "models.yaml"

    path.write_bytes(b"memory_fit: {stack_gb: \xff\xfe}\n")
    with pytest.raises(FitConfigError, match="cannot read"):
        load_inventory(path)

    path.write_text("memory_fit: {stack_gb: " + "9" * 5000 + "}\n", encoding="utf-8")
    with pytest.raises(FitConfigError, match="cannot read"):
        load_inventory(path)

    path.write_text("[" * 100_000, encoding="utf-8")
    with pytest.raises(FitConfigError, match="cannot read"):
        load_inventory(path)


def test_an_unreadable_profile_is_a_profile_error(tmp_path, monkeypatch):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    report = HardwareReport(os="linux", platform="Linux", memory=MemoryInfo(visible_bytes=GIB))
    _write_project(tmp_path)
    profile_file = tmp_path / "profiles" / "test-fit.yaml"

    profile_file.write_bytes(b"profile: {id: test-fit, role: \xff}\n")
    with pytest.raises(ProfileError, match="cannot read profile test-fit"):
        check_profile_fit("test-fit", report, root=tmp_path)

    profile_file.write_bytes(b"profile: {id: test-fit, role: serving, n: " + b"9" * 5000 + b"}\n")
    with pytest.raises(ProfileError, match="cannot read profile test-fit"):
        check_profile_fit("test-fit", report, root=tmp_path)

    profile_file.write_bytes(b"[" * 100_000)
    with pytest.raises(ProfileError, match="cannot read profile test-fit"):
        check_profile_fit("test-fit", report, root=tmp_path)


@pytest.mark.parametrize("flaw", ["models-not-utf8", "profile-not-utf8", "huge-ctx"])
def test_fit_cli_exits_1_with_a_message_not_a_traceback(tmp_path, monkeypatch, capsys, flaw):
    _write_project(tmp_path)
    if flaw == "models-not-utf8":
        (tmp_path / "tools" / "models.yaml").write_bytes(b"memory_fit: \xff\n")
    elif flaw == "profile-not-utf8":
        (tmp_path / "profiles" / "test-fit.yaml").write_bytes(b"profile: \xff\n")
    else:
        text = (tmp_path / "profiles" / "test-fit.yaml").read_text(encoding="utf-8")
        (tmp_path / "profiles" / "test-fit.yaml").write_text(
            text.replace("ctx_size: 8192", "ctx_size: 1" + "0" * 400), encoding="utf-8"
        )
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    saved = tmp_path / "hardware.json"
    saved.write_text(HardwareReport(os="linux", platform="Linux").to_json(), encoding="utf-8")

    code = profile_mod.main(["fit", "test-fit", "--report", str(saved), "--json"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("error: ")
    assert "Traceback" not in captured.err
