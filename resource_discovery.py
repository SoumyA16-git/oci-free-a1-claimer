"""OCI resource discovery, tenancy inventory scanning, and interactive setup wizard."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import oci

from config import ALLOWED_SHAPE, AppConfig, update_config_yaml
from logger import get_logger
from oci_client import OciClientBundle, extract_oci_error_details, paginate

logger = get_logger("discovery")

TERMINATED_STATES = {"TERMINATED"}
TERMINATING_OR_TERMINATED = {"TERMINATED", "TERMINATING"}


@dataclass
class A1InstanceSummary:
    id: str
    display_name: str
    compartment_id: str
    availability_domain: str
    shape: str
    ocpus: float
    memory_in_gbs: float
    lifecycle_state: str
    time_created: str | None = None
    freeform_tags: dict[str, str] = field(default_factory=dict)


@dataclass
class AccountLimitSummary:
    a1_ocpu_limit: float | None = None
    a1_ocpu_used: float | None = None
    a1_ocpu_available: float | None = None
    a1_memory_limit_gb: float | None = None
    a1_memory_used_gb: float | None = None
    a1_memory_available_gb: float | None = None
    block_storage_limit_gb: float | None = None
    block_storage_used_gb: float | None = None
    block_storage_available_gb: float | None = None
    note: str = ""

    def format_line(self) -> str:
        parts: list[str] = []
        if self.a1_ocpu_limit is not None:
            ocpu_str = f"A1 OCPU: limit={self.a1_ocpu_limit:g}"
            if self.a1_ocpu_used is not None and self.a1_ocpu_available is not None:
                ocpu_str += f" (used={self.a1_ocpu_used:g}, avail={self.a1_ocpu_available:g})"
            parts.append(ocpu_str)
        if self.a1_memory_limit_gb is not None:
            mem_str = f"A1 RAM: limit={self.a1_memory_limit_gb:g} GB"
            if self.a1_memory_used_gb is not None and self.a1_memory_available_gb is not None:
                mem_str += f" (used={self.a1_memory_used_gb:g} GB, avail={self.a1_memory_available_gb:g} GB)"
            parts.append(mem_str)
        if self.block_storage_limit_gb is not None:
            stg_str = f"Block Storage: limit={self.block_storage_limit_gb:g} GB"
            if self.block_storage_used_gb is not None and self.block_storage_available_gb is not None:
                stg_str += f" (used={self.block_storage_used_gb:g} GB, avail={self.block_storage_available_gb:g} GB)"
            parts.append(stg_str)
        return " | ".join(parts) if parts else (self.note or "OCI Limits unavailable")


@dataclass
class TenancyInventory:
    tenancy_ocid: str
    tenancy_name: str
    home_region: str
    target_compartment_ocid: str
    accessible_compartments: list[str]
    availability_domains: list[str]
    a1_instances: list[A1InstanceSummary]
    total_allocated_ocpus: float
    total_allocated_memory_gb: float
    total_block_storage_gb: float
    fault_domains_by_ad: dict[str, list[str]] = field(default_factory=dict)
    image_name: str = ""
    image_os: str = ""
    image_os_version: str = ""
    account_limits: AccountLimitSummary | None = None
    storage_scan_warnings: list[str] = field(default_factory=list)

    @property
    def non_terminated_a1_count(self) -> int:
        return len(self.a1_instances)


def resolve_target_compartment(config: AppConfig, clients: OciClientBundle) -> str:
    """Returns configured compartment OCID, or defaults to tenancy root OCID."""
    configured = config.oci.compartment_ocid.strip()
    return configured if configured else clients.tenancy_ocid


def list_accessible_compartments(clients: OciClientBundle, target_compartment: str) -> list[str]:
    """Discovers active compartments across the tenancy, always including root and target."""
    compartments = [clients.tenancy_ocid]
    if target_compartment and target_compartment not in compartments:
        compartments.append(target_compartment)

    try:
        sub_comps = paginate(
            clients.identity.list_compartments,
            clients.tenancy_ocid,
            compartment_id_in_subtree=True,
            lifecycle_state="ACTIVE",
        )
        for comp in sub_comps:
            cid = getattr(comp, "id", None)
            if cid and cid not in compartments:
                compartments.append(cid)
    except oci.exceptions.ServiceError as exc:
        details = extract_oci_error_details(exc)
        logger.warning(
            "Could not list all child compartments (code=%s); scanning configured compartment(s) only.",
            details["code"],
        )
    return compartments


def _extract_shape_allocation(instance: Any) -> tuple[float, float]:
    shape_cfg = getattr(instance, "shape_config", None)
    if shape_cfg is not None:
        ocpus = float(getattr(shape_cfg, "ocpus", 0.0) or 0.0)
        memory = float(getattr(shape_cfg, "memory_in_gbs", 0.0) or 0.0)
        return ocpus, memory
    return 0.0, 0.0


def discover_fault_domains(
    clients: OciClientBundle,
    compartment_id: str,
    availability_domains: list[str],
) -> dict[str, list[str]]:
    """Dynamically retrieves fault domains for every availability domain."""
    fd_map: dict[str, list[str]] = {}
    for ad_name in availability_domains:
        names: list[str] = []
        for comp in (compartment_id, clients.tenancy_ocid):
            if not comp:
                continue
            try:
                fds = paginate(clients.identity.list_fault_domains, comp, ad_name)
                names = [str(fd.name) for fd in fds if isinstance(getattr(fd, "name", None), str)]
                if names:
                    break
            except oci.exceptions.ServiceError:
                continue
            except Exception:
                continue
        fd_map[ad_name] = names
    return fd_map


def inspect_configured_image(clients: OciClientBundle, image_ocid: str) -> tuple[str, str, str]:
    """Fetches configured image metadata (operating_system, os_version, display_name)."""
    if not image_ocid.strip():
        return "", "", ""
    try:
        img = clients.compute.get_image(image_ocid.strip()).data
        os_name = getattr(img, "operating_system", None)
        os_ver = getattr(img, "operating_system_version", None)
        disp = getattr(img, "display_name", None)
        return (
            os_name if isinstance(os_name, str) else "",
            os_ver if isinstance(os_ver, str) else "",
            disp if isinstance(disp, str) else "",
        )
    except oci.exceptions.ServiceError:
        return "", "", ""
    except Exception:
        return "", "", ""


def _as_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def fetch_account_limits(
    clients: OciClientBundle,
    availability_domains: list[str],
) -> AccountLimitSummary:
    """Fetches actual OCI service limits & availability for Ampere A1 and block storage."""
    summary = AccountLimitSummary()
    if getattr(clients, "limits", None) is None:
        summary.note = "Limits client not initialized"
        return summary

    first_ad = availability_domains[0] if availability_domains else None

    def _query_avail(service: str, limit_name: str, ad: str | None) -> tuple[float | None, float | None, float | None]:
        try:
            kwargs: dict[str, Any] = {}
            if ad:
                kwargs["availability_domain"] = ad
            data = clients.limits.get_resource_availability(
                service,
                limit_name,
                clients.tenancy_ocid,
                **kwargs,
            ).data
            quota_val = _as_float(getattr(data, "effective_quota_value", None))
            used_val = _as_float(getattr(data, "fractional_usage", None))
            if used_val is None:
                used_val = _as_float(getattr(data, "used", None))
            avail_val = _as_float(getattr(data, "fractional_availability", None))
            if avail_val is None:
                avail_val = _as_float(getattr(data, "available", None))
            return quota_val, used_val, avail_val
        except Exception:
            return None, None, None

    def _query_limit_value(service: str, limit_name: str, ad: str | None) -> float | None:
        try:
            kwargs: dict[str, Any] = {"name": limit_name}
            if ad:
                kwargs["availability_domain"] = ad
            vals = paginate(clients.limits.list_limit_values, clients.tenancy_ocid, service, **kwargs)
            for item in vals:
                v = _as_float(getattr(item, "value", None))
                if v is not None:
                    return v
        except Exception:
            pass
        return None

    # A1 OCPU & RAM (AD-scoped)
    ocpu_q, ocpu_u, ocpu_a = _query_avail("compute", "standard-a1-core-count", first_ad)
    if ocpu_q is None:
        ocpu_q = _query_limit_value("compute", "standard-a1-core-count", first_ad)
    summary.a1_ocpu_limit = ocpu_q
    summary.a1_ocpu_used = ocpu_u
    summary.a1_ocpu_available = ocpu_a

    mem_q, mem_u, mem_a = _query_avail("compute", "standard-a1-memory-count", first_ad)
    if mem_q is None:
        mem_q = _query_limit_value("compute", "standard-a1-memory-count", first_ad)
    summary.a1_memory_limit_gb = mem_q
    summary.a1_memory_used_gb = mem_u
    summary.a1_memory_available_gb = mem_a

    # Block storage (AD-scoped or region-scoped depending on realm)
    stg_q, stg_u, stg_a = _query_avail("block-storage", "total-storage-gb", first_ad)
    if stg_q is None:
        stg_q, stg_u, stg_a = _query_avail("block-storage", "total-storage-gb", None)
    if stg_q is None:
        stg_q = _query_limit_value("block-storage", "total-storage-gb", first_ad) or _query_limit_value(
            "block-storage", "total-storage-gb", None
        )
    summary.block_storage_limit_gb = stg_q
    summary.block_storage_used_gb = stg_u
    summary.block_storage_available_gb = stg_a

    if (
        summary.a1_ocpu_limit is None
        and summary.a1_memory_limit_gb is None
        and summary.block_storage_limit_gb is None
    ):
        summary.note = "Could not retrieve OCI service limits (check IAM limits read permission)"

    return summary


def discover_inventory(clients: OciClientBundle, config: AppConfig) -> TenancyInventory:
    """Retrieves ADs, fault domains, existing A1 instances, and block/boot volume usage."""
    target_compartment = resolve_target_compartment(config, clients)
    ad_objs = paginate(clients.identity.list_availability_domains, clients.tenancy_ocid)
    availability_domains = [ad.name for ad in ad_objs if getattr(ad, "name", None)]
    logger.info("Availability domains detected: %d", len(availability_domains))

    fault_domains_by_ad = discover_fault_domains(clients, target_compartment, availability_domains)
    total_fds = sum(len(v) for v in fault_domains_by_ad.values())
    logger.info("Fault domains detected: %d across %d AD(s)", total_fds, len(availability_domains))

    image_os, image_os_ver, image_name = inspect_configured_image(clients, config.instance.image_ocid)
    account_limits = fetch_account_limits(clients, availability_domains)
    logger.info("OCI Account Limits -> %s", account_limits.format_line())

    accessible_compartments = list_accessible_compartments(clients, target_compartment)
    a1_instances: list[A1InstanceSummary] = []
    seen_instance_ids: set[str] = set()
    warnings: list[str] = []

    for comp_id in accessible_compartments:
        try:
            instances = paginate(clients.compute.list_instances, comp_id)
        except oci.exceptions.ServiceError as exc:
            details = extract_oci_error_details(exc)
            warnings.append(f"Skipped instances in compartment {comp_id}: {details['code']}")
            continue

        for inst in instances:
            inst_id = getattr(inst, "id", "")
            if not inst_id or inst_id in seen_instance_ids:
                continue
            state = str(getattr(inst, "lifecycle_state", "")).upper()
            if state in TERMINATED_STATES:
                continue
            shape = str(getattr(inst, "shape", ""))
            if shape != ALLOWED_SHAPE:
                continue
            seen_instance_ids.add(inst_id)
            ocpus, memory_gb = _extract_shape_allocation(inst)
            time_created = getattr(inst, "time_created", None)
            a1_instances.append(
                A1InstanceSummary(
                    id=inst_id,
                    display_name=str(getattr(inst, "display_name", "")),
                    compartment_id=str(getattr(inst, "compartment_id", comp_id)),
                    availability_domain=str(getattr(inst, "availability_domain", "")),
                    shape=shape,
                    ocpus=ocpus,
                    memory_in_gbs=memory_gb,
                    lifecycle_state=state,
                    time_created=time_created.isoformat() if hasattr(time_created, "isoformat") else str(time_created or ""),
                    freeform_tags=dict(getattr(inst, "freeform_tags", None) or {}),
                )
            )

    total_ocpus = sum(inst.ocpus for inst in a1_instances)
    total_memory = sum(inst.memory_in_gbs for inst in a1_instances)

    # Sum accessible boot volumes and block volumes across compartments
    total_storage_gb = 0.0
    seen_vol_ids: set[str] = set()

    for comp_id in accessible_compartments:
        for ad_name in availability_domains:
            try:
                boot_vols = paginate(
                    clients.blockstorage.list_boot_volumes,
                    availability_domain=ad_name,
                    compartment_id=comp_id,
                )
                for bv in boot_vols:
                    bv_id = getattr(bv, "id", "")
                    state = str(getattr(bv, "lifecycle_state", "")).upper()
                    if bv_id and bv_id not in seen_vol_ids and state not in TERMINATING_OR_TERMINATED:
                        seen_vol_ids.add(bv_id)
                        total_storage_gb += float(getattr(bv, "size_in_gbs", 0.0) or 0.0)
            except oci.exceptions.ServiceError as exc:
                details = extract_oci_error_details(exc)
                warnings.append(
                    f"Could not inspect boot volumes in {comp_id} / {ad_name}: {details['code']}"
                )

        try:
            block_vols = paginate(clients.blockstorage.list_volumes, compartment_id=comp_id)
            for vol in block_vols:
                vol_id = getattr(vol, "id", "")
                state = str(getattr(vol, "lifecycle_state", "")).upper()
                if vol_id and vol_id not in seen_vol_ids and state not in TERMINATING_OR_TERMINATED:
                    seen_vol_ids.add(vol_id)
                    total_storage_gb += float(getattr(vol, "size_in_gbs", 0.0) or 0.0)
        except oci.exceptions.ServiceError as exc:
            details = extract_oci_error_details(exc)
            warnings.append(f"Could not inspect block volumes in {comp_id}: {details['code']}")

    logger.info(
        "A1 allocated resources: %g OCPU / %g GB (%d instance(s), %g GB block storage)",
        total_ocpus,
        total_memory,
        len(a1_instances),
        total_storage_gb,
    )

    return TenancyInventory(
        tenancy_ocid=clients.tenancy_ocid,
        tenancy_name=clients.tenancy_name,
        home_region=clients.home_region,
        target_compartment_ocid=target_compartment,
        accessible_compartments=accessible_compartments,
        availability_domains=availability_domains,
        a1_instances=a1_instances,
        total_allocated_ocpus=total_ocpus,
        total_allocated_memory_gb=total_memory,
        total_block_storage_gb=total_storage_gb,
        fault_domains_by_ad=fault_domains_by_ad,
        image_name=image_name,
        image_os=image_os,
        image_os_version=image_os_ver,
        account_limits=account_limits,
        storage_scan_warnings=warnings,
    )


def list_arm_images(
    clients: OciClientBundle,
    compartment_id: str,
    limit: int = 15,
    ubuntu_only: bool = True,
    exclude_minimal: bool = True,
) -> list[Any]:
    """Lists compatible standard (non-Minimal) ARM64 Ubuntu images for VM.Standard.A1.Flex."""
    all_images = paginate(
        clients.compute.list_images,
        compartment_id,
        shape=ALLOWED_SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    )
    filtered: list[Any] = []
    for img in all_images:
        name = str(getattr(img, "display_name", ""))
        os_name = str(getattr(img, "operating_system", ""))
        lower = f"{os_name} {name}".lower()
        if "gpu" in lower or "nvidia" in lower:
            continue
        if ubuntu_only and "ubuntu" not in lower:
            continue
        if exclude_minimal and "minimal" in lower:
            continue
        filtered.append(img)
        if len(filtered) >= limit:
            break
    return filtered


def list_vcns_and_subnets(
    clients: OciClientBundle,
    compartment_ids: list[str],
) -> tuple[list[Any], list[Any]]:
    """Lists existing VCNs and subnets across accessible compartments."""
    vcns: list[Any] = []
    subnets: list[Any] = []
    seen_vcns: set[str] = set()
    seen_subnets: set[str] = set()

    for comp_id in compartment_ids:
        try:
            for vcn in paginate(clients.virtual_network.list_vcns, comp_id):
                vid = getattr(vcn, "id", "")
                if vid and vid not in seen_vcns:
                    seen_vcns.add(vid)
                    vcns.append(vcn)
            for subnet in paginate(clients.virtual_network.list_subnets, comp_id):
                sid = getattr(subnet, "id", "")
                if sid and sid not in seen_subnets:
                    seen_subnets.add(sid)
                    subnets.append(subnet)
        except oci.exceptions.ServiceError:
            continue
    return vcns, subnets


def _prompt_choice(prompt: str, max_index: int, allow_skip: bool = True) -> int | None:
    while True:
        raw = input(prompt).strip()
        if allow_skip and raw == "":
            return None
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= max_index:
                return idx - 1
        print(f"Please enter a number between 1 and {max_index}" + (" (or press Enter to skip)" if allow_skip else "") + ".")


def run_discovery_wizard(
    clients: OciClientBundle,
    config: AppConfig,
    interactive: bool = True,
) -> dict[str, Any]:
    """Displays discovered OCI resources and optionally guides user to update config.yaml."""
    inventory = discover_inventory(clients, config)

    print("\n=== OCI TENANCY & RESOURCE DISCOVERY ===")
    print(f"Tenancy Name     : {inventory.tenancy_name or '(unknown)'}")
    print(f"Tenancy OCID     : {inventory.tenancy_ocid}")
    print(f"Home Region      : {inventory.home_region}")
    print(f"Target Compart.  : {inventory.target_compartment_ocid}")
    print(f"Availability Dom.: {', '.join(inventory.availability_domains) or 'None found'}")
    for ad_name in inventory.availability_domains:
        fds = inventory.fault_domains_by_ad.get(ad_name, [])
        print(f"  Fault Domains ({ad_name}): {', '.join(fds) if fds else 'Auto/Default'}")
    print(
        f"Existing A1 Used : {inventory.total_allocated_ocpus:g} OCPU / "
        f"{inventory.total_allocated_memory_gb:g} GB RAM "
        f"({inventory.non_terminated_a1_count} instance(s))"
    )
    print(f"Block Storage    : {inventory.total_block_storage_gb:g} GB / {config.resources.max_block_storage_gb} GB")
    if inventory.account_limits is not None:
        print(f"OCI Account Limit: {inventory.account_limits.format_line()}")

    if inventory.a1_instances:
        print("\nExisting A1 Instances:")
        for inst in inventory.a1_instances:
            print(
                f"  - {inst.display_name} [{inst.lifecycle_state}] | "
                f"{inst.ocpus:g} OCPU / {inst.memory_in_gbs:g} GB | {inst.availability_domain}"
            )

    if inventory.storage_scan_warnings:
        print("\nDiscovery Warnings:")
        for w in inventory.storage_scan_warnings:
            print(f"  ! {w}")

    # List compartments with names when possible
    comp_choices: list[tuple[str, str]] = [(clients.tenancy_ocid, f"{inventory.tenancy_name or 'root'} (Tenancy Root)")]
    try:
        sub_comps = paginate(
            clients.identity.list_compartments,
            clients.tenancy_ocid,
            compartment_id_in_subtree=True,
            lifecycle_state="ACTIVE",
        )
        for c in sub_comps:
            comp_choices.append((c.id, f"{c.name} ({c.id})"))
    except oci.exceptions.ServiceError:
        pass

    selected_compartment = inventory.target_compartment_ocid
    if interactive and len(comp_choices) > 1:
        print("\nAvailable Compartments:")
        for i, (cid, cname) in enumerate(comp_choices, start=1):
            marker = " [current]" if cid == selected_compartment else ""
            print(f"  {i}. {cname}{marker}")
        picked = _prompt_choice(
            f"Select launch compartment [1-{len(comp_choices)}] (Enter to keep current): ",
            len(comp_choices),
        )
        if picked is not None:
            selected_compartment = comp_choices[picked][0]

    # Discover Ubuntu ARM64 images (excluding Minimal)
    images = list_arm_images(
        clients,
        selected_compartment,
        ubuntu_only=config.safety.ubuntu_only,
        exclude_minimal=config.safety.exclude_minimal_images,
    )
    print(f"\nCompatible Standard Ubuntu ARM64 Images ({ALLOWED_SHAPE}):")
    if not images:
        print("  No compatible standard Ubuntu ARM64 images found in this compartment.")
    else:
        for i, img in enumerate(images, start=1):
            print(f"  {i}. {img.display_name} | {img.operating_system} {img.operating_system_version} | {img.id}")

    selected_image: str | None = None
    if interactive and images:
        picked = _prompt_choice(
            f"Select ARM64 image [1-{len(images)}] (Enter to skip): ",
            len(images),
        )
        if picked is not None:
            selected_image = images[picked].id

    # Discover VCNs and Subnets
    vcns, subnets = list_vcns_and_subnets(clients, inventory.accessible_compartments)
    print("\nExisting VCNs:")
    if not vcns:
        print("  None found. Create a VCN + Subnet in Oracle Cloud Console before live provisioning.")
    else:
        vcn_map = {v.id: v.display_name for v in vcns}
        for v in vcns:
            print(f"  - {v.display_name} ({v.cidr_block}) | {v.id}")

        print("\nExisting Subnets:")
        if not subnets:
            print("  No subnets found. Create a subnet inside your VCN in Oracle Cloud Console.")
        else:
            for i, sub in enumerate(subnets, start=1):
                vcn_name = vcn_map.get(sub.vcn_id, sub.vcn_id)
                access = "Private" if getattr(sub, "prohibit_public_ip_on_vnic", False) else "Public"
                print(f"  {i}. {sub.display_name} [{access}] ({sub.cidr_block}) in VCN '{vcn_name}' | {sub.id}")

    selected_subnet: str | None = None
    if interactive and subnets:
        picked = _prompt_choice(
            f"Select Subnet [1-{len(subnets)}] (Enter to skip): ",
            len(subnets),
        )
        if picked is not None:
            selected_subnet = subnets[picked].id

    selected_ssh_path: str | None = None
    if interactive:
        ssh_raw = input(
            f"\nEnter SSH public key (.pub) path (Enter to keep '{config.instance.ssh_public_key_file or 'unset'}'): "
        ).strip()
        if ssh_raw:
            selected_ssh_path = ssh_raw

    updates_oci: dict[str, Any] = {"home_region": inventory.home_region}
    if selected_compartment != clients.tenancy_ocid or config.oci.compartment_ocid.strip():
        updates_oci["compartment_ocid"] = selected_compartment

    updates_instance: dict[str, Any] = {}
    if selected_image:
        updates_instance["image_ocid"] = selected_image
    if selected_subnet:
        updates_instance["subnet_ocid"] = selected_subnet
    if selected_ssh_path:
        updates_instance["ssh_public_key_file"] = selected_ssh_path

    if interactive and (updates_oci or updates_instance):
        confirm = input("\nSave selected settings to config.yaml? [y/N]: ").strip().lower()
        if confirm in {"y", "yes"}:
            update_config_yaml(
                config.config_path,
                oci_updates=updates_oci,
                instance_updates=updates_instance,
            )
            print(f"Updated {config.config_path} successfully.")

    if not (selected_subnet or config.instance.subnet_ocid.strip()):
        print(
            "\nAction required: Configure instance.subnet_ocid in config.yaml using an existing "
            "VCN subnet before running --live."
        )
    if not (selected_image or config.instance.image_ocid.strip()):
        print(
            "Action required: Configure instance.image_ocid in config.yaml with an ARM64 Ubuntu or "
            "Oracle Linux image OCID before running --live."
        )

    return {
        "inventory": inventory,
        "images": images,
        "vcns": vcns,
        "subnets": subnets,
        "selected_image": selected_image,
        "selected_subnet": selected_subnet,
        "selected_compartment": selected_compartment,
    }
