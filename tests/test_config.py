"""Tests for configuration loading, dynamic A1 priority generation, and shape safety."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import (
    ALLOWED_SHAPE,
    ShapeConfigOption,
    generate_a1_configurations,
    load_config,
    read_ssh_public_key,
    validate_config,
)


def test_dynamic_priority_2_ocpu_12_gb_order():
    configs = generate_a1_configurations(max_ocpus=2, max_memory_gb=12)
    # 2 OCPU: 12..2 (11 items) + 1 OCPU: 12..1 (12 items) = 23 items
    assert len(configs) == 23
    assert configs[0] == ShapeConfigOption(ocpus=2, memory_in_gbs=12)
    assert configs[10] == ShapeConfigOption(ocpus=2, memory_in_gbs=2)
    assert configs[11] == ShapeConfigOption(ocpus=1, memory_in_gbs=12)
    assert configs[-1] == ShapeConfigOption(ocpus=1, memory_in_gbs=1)
    assert all(c.memory_in_gbs >= c.ocpus for c in configs)


def test_custom_configurations_validation():
    custom = [{"ocpus": 2, "memory_in_gbs": 8}, {"ocpus": 1, "memory_in_gbs": 4}]
    configs = generate_a1_configurations(max_ocpus=2, max_memory_gb=12, custom_configurations=custom)
    assert configs == [ShapeConfigOption(2, 8), ShapeConfigOption(1, 4)]

    with pytest.raises(ValueError):
        generate_a1_configurations(
            max_ocpus=2,
            max_memory_gb=12,
            custom_configurations=[{"ocpus": 2, "memory_in_gbs": 1}],
        )


@pytest.mark.parametrize(
    "forbidden_shape",
    [
        "VM.Standard.E2.1.Micro",
        "VM.Standard.A2.Flex",
        "VM.Standard.A4.Flex",
        "VM.Standard.E4.Flex",
        "VM.Standard3.Flex",
        "VM.GPU.A10.1",
    ],
)
def test_excludes_micro_and_paid_shapes(base_config, forbidden_shape: str):
    base_config.instance.shape = forbidden_shape
    res = validate_config(base_config, require_launch_fields=True)
    assert not res.is_valid
    assert any(ALLOWED_SHAPE in err for err in res.errors)


def test_rejects_non_ubuntu_operating_system(base_config):
    base_config.instance.operating_system = "Oracle Linux"
    res = validate_config(base_config, require_launch_fields=True)
    assert not res.is_valid
    assert any("Ubuntu" in err for err in res.errors)


def test_rejects_private_key_as_ssh_public_key(tmp_path: Path):
    priv = tmp_path / "id_rsa"
    priv.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n")
    with pytest.raises(ValueError, match="PRIVATE key"):
        read_ssh_public_key(priv)


def test_load_config_and_env(tmp_path: Path, ssh_pub_file: Path, oci_config_file: Path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
oci:
  config_file: "{oci_config_file.as_posix()}"
  profile: "DEFAULT"
  home_region: "ap-mumbai-1"
instance:
  shape: "VM.Standard.A1.Flex"
  display_name: "Test-A1"
  image_ocid: "ocid1.image.oc1.ap-mumbai-1.abc"
  subnet_ocid: "ocid1.subnet.oc1.ap-mumbai-1.def"
  ssh_public_key_file: "{ssh_pub_file.as_posix()}"
  boot_volume_size_gb: 50
resources:
  max_ocpus: 2
  max_memory_gb: 12
  max_block_storage_gb: 200
""",
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("TELEGRAM_BOT_TOKEN=tok123\nTELEGRAM_CHAT_ID=456\n", encoding="utf-8")

    loaded = load_config(cfg_path, env_path)
    assert loaded.instance.shape == ALLOWED_SHAPE
    assert loaded.telegram.bot_token == "tok123"
    assert loaded.telegram.chat_id == "456"
    assert validate_config(loaded, require_launch_fields=True).is_valid
