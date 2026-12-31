"""数据集部署成功后自动登记样本范围与默认执行规则。

发布索引里的数据集资产只描述节点目录、文件与 case；部署回执写完库存后，平台据此
登记 ``dataset_manifest``（全量与最小 Lite），并补一条不带执行配置的 Profile 契约，
让控制台的任务规划可以直接选择该数据集并提交测评，而无需再手工录入样本清单。
"""

from __future__ import annotations

import asyncio
import hashlib
import re

from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, write_manifest
from autoeval.catalog.models import Asset, AssetVersion, DatasetManifest, EvaluationProfile
from autoeval.resources.release_asset_meta import asset_scope, catalog_metadata

# 发布索引 dataset_key → 平台业务目录（asset_key, 展示名称）
DATASET_CATALOG = {
    "deepswe": ("DeepSWE", "DeepSWE"),
    "automation_bench": ("AutomationBench", "AutomationBench"),
    "gpqa": ("gpqa-diamond", "GPQA Diamond"),
    "mmmu_pro": ("MMMU-Pro", "MMMU-Pro"),
}

# 平台业务目录 asset_key → 任务规划/Profile 使用的 dataset_name
PROFILE_DATASET_NAMES = {
    "DeepSWE": "DeepSWE",
    "AutomationBench": "AutomationBench",
    "gpqa-diamond": "GPQA",
    "MMMU-Pro": "MMMU-Pro",
}

SCENARIO_FAMILIES = {
    "pier_agent": "pier",
    "harbor_agent": "harbor",
    "llm_accuracy": "aisbench",
}


async def full_dataset_manifest_versions(
    session,
    dataset_keys: list[str] | None = None,
    release_index: dict | None = None,
) -> dict[str, list[str]]:
    """查询每个数据集当前全量 manifest 对应的部署版本，供发布前校验。

    资产身份优先读取 release index 的 ``platform`` 元数据，旧条目回退到内置目录表；
    每个数据集取最近登记的全量 manifest（忽略 smoke 层级与历史旧版本）。
    """
    requested = {str(item) for item in (dataset_keys or []) if str(item).strip()}
    keys: set[str] = set(requested)
    if not requested:
        keys.update(DATASET_CATALOG)
        for item in (release_index or {}).get("assets") or []:
            key = str(item.get("dataset_key") or "").strip()
            if key:
                keys.add(key)
    key_to_asset: dict[str, str] = {}
    asset_to_key: dict[str, str] = {}
    for key in sorted(keys):
        metadata: dict = {}
        if release_index:
            for item in release_index.get("assets") or []:
                if str(item.get("dataset_key") or "") == key:
                    metadata = catalog_metadata(item) or metadata
                    if metadata.get("catalog_asset_key") or metadata.get("asset_key"):
                        break
        mapping = DATASET_CATALOG.get(key)
        asset_key = (
            metadata.get("catalog_asset_key")
            or metadata.get("asset_key")
            or (mapping[0] if mapping else key)
        )
        key_to_asset[key] = str(asset_key)
        asset_to_key.setdefault(str(asset_key), key)
    if not key_to_asset:
        return {}
    rows = (
        await session.execute(
            select(
                Asset.asset_key,
                AssetVersion.version,
                AssetVersion.metadata_json,
                DatasetManifest.created_at,
            )
            .join(AssetVersion, AssetVersion.asset_id == Asset.id)
            .join(
                DatasetManifest,
                DatasetManifest.dataset_version_id == AssetVersion.id,
            )
            .where(
                Asset.kind == "dataset",
                Asset.asset_key.in_(sorted(set(key_to_asset.values()))),
                DatasetManifest.scope == "full",
            )
        )
    ).all()
    latest: dict[str, tuple] = {}
    # 按全量 manifest 登记时间排序，而不是较早的资产版本创建时间；
    # 新登记的 manifest 可以引用已有资产版本。
    for asset_key, version, metadata, created_at in rows:
        if asset_scope(
            {
                "asset_scope": (metadata or {}).get("asset_scope"),
                "dataset_version": version,
            }
        ) == "smoke":
            continue
        dataset_key = asset_to_key.get(str(asset_key), str(asset_key))
        if requested and dataset_key not in requested:
            continue
        rank = (created_at, str(version))
        current = latest.get(dataset_key)
        if current is None or rank > current[0]:
            latest[dataset_key] = (rank, str(version), dict(metadata or {}))
    result: dict[str, list[str]] = {}
    for dataset_key, (_rank, version, metadata) in latest.items():
        mapped = [
            str(item)
            for item in (metadata.get("deployment_dataset_versions") or [])
            if item
        ]
        result[dataset_key] = sorted(set(mapped or [version]))
    return result

DEFAULT_CONTRACTS = {
    ("DeepSWE", "pier"): {
        "family": "pier",
        "source_url": "https://github.com/datacurve-ai/pier",
        "revision": "df89f994623a0a6a57229103b6fe910766693c30",
        "scorer_reference": "pier_agent/mini-swe-agent",
        "scorer_sha256": "0" * 64,
        "parallelism_owner": "tool",
    },
    ("DeepSWE", "harbor"): {
        "family": "harbor",
        "source_url": "https://github.com/AISBench/benchmark",
        "revision": "eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c",
        "scorer_reference": "ais_bench/benchmark/summarizers/harbor.py",
        "scorer_sha256": "57f53960a3407b0458205efd19c499f5e8ba16f4fc8efd57d942b73c169f8022",
        "parallelism_owner": "tool",
    },
    ("AutomationBench", "pier"): {
        "family": "pier",
        "source_url": "https://github.com/datacurve-ai/pier",
        "revision": "df89f994623a0a6a57229103b6fe910766693c30",
        "scorer_reference": "automationbench_adapter/evaluator.py",
        "scorer_sha256": "9e89a929dcf21270d71469d4e051e2e89cad6f55054098dcce3896103f2e0f9e",
        "parallelism_owner": "tool",
    },
    ("AutomationBench", "harbor"): {
        "family": "harbor",
        "source_url": "https://github.com/AISBench/benchmark",
        "revision": "eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c",
        "scorer_reference": "ais_bench/benchmark/summarizers/harbor.py",
        "scorer_sha256": "57f53960a3407b0458205efd19c499f5e8ba16f4fc8efd57d942b73c169f8022",
        "parallelism_owner": "tool",
    },
    ("GPQA", "aisbench"): {
        "family": "aisbench",
        "source_url": "https://github.com/AISBench/benchmark",
        "revision": "525ed1779f50a8ac068b8638771f633a151e769f",
        "scorer_reference": "ais_bench/benchmark/datasets/gpqa.py",
        "scorer_sha256": "0" * 64,
        "parallelism_owner": "tool",
    },
    ("MMMU-Pro", "aisbench"): {
        "family": "aisbench",
        "source_url": "https://github.com/AISBench/benchmark",
        "revision": "525ed1779f50a8ac068b8638771f633a151e769f",
        "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py",
        "scorer_sha256": "0" * 64,
        "parallelism_owner": "tool",
    },
}

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def manifest_samples(entry: dict) -> list[dict]:
    """从数据集资产条目的 case 映射生成确定性样本清单（保持资产声明顺序）。"""
    samples: list[dict] = []
    seen: set[str] = set()
    for case in entry.get("cases") or []:
        if not isinstance(case, dict):
            continue
        sample_id = str(case.get("case_id") or case.get("sample_id") or "").strip()
        if not sample_id or sample_id in seen:
            continue
        seen.add(sample_id)
        identity = {
            "sample_id": sample_id,
            **{
                key: case[key]
                for key in sorted(case)
                if key not in {"case_id", "sample_id"}
            },
        }
        digest = hashlib.sha256(canonical_manifest(identity)).hexdigest()
        samples.append({"sample_id": sample_id, "sha256": digest})
    return samples


async def _catalog_asset(session, dataset_key: str, entry: dict | None = None) -> Asset | None:
    metadata = catalog_metadata(entry)
    mapping = DATASET_CATALOG.get(dataset_key)
    asset_key = str(
        metadata.get("catalog_asset_key")
        or metadata.get("asset_key")
        or (mapping[0] if mapping else dataset_key)
        or dataset_key
    )
    name = str(
        metadata.get("catalog_name")
        or metadata.get("name")
        or (mapping[1] if mapping else asset_key)
        or asset_key
    )
    asset = await session.scalar(
        select(Asset).where(Asset.asset_key == asset_key, Asset.kind == "dataset")
    )
    if asset is not None:
        return asset
    asset = await session.scalar(
        select(Asset).where(Asset.name == name, Asset.kind == "dataset")
    )
    if asset is not None:
        return asset
    asset = Asset(asset_key=asset_key, name=name, kind="dataset")
    session.add(asset)
    await session.flush()
    return asset


async def _catalog_version(session, asset: Asset, entry: dict) -> AssetVersion:
    version_name = str(entry.get("dataset_version") or "").strip()
    source = " ".join(
        str(entry.get(key) or "") for key in ("source", "dataset_version", "tool")
    )
    commit = next(iter(_COMMIT_RE.findall(source)), None)
    rows = list(
        await session.scalars(
            select(AssetVersion)
            .where(AssetVersion.asset_id == asset.id)
            .order_by(AssetVersion.created_at.desc(), AssetVersion.id)
        )
    )
    matched = None
    for row in rows:
        if version_name and row.version == version_name:
            matched = row
            break
    if matched is None:
        for row in rows:
            if version_name and len(version_name) >= 6 and version_name in row.version:
                matched = row
                break
            if commit and commit in row.version:
                matched = row
                break
    if matched is None:
        matched = AssetVersion(
            asset_id=asset.id,
            version=version_name or "deployed",
            metadata_json={},
        )
        session.add(matched)
        await session.flush()
    if version_name:
        metadata = dict(matched.metadata_json or {})
        mapped = list(metadata.get("deployment_dataset_versions") or [])
        if version_name not in mapped:
            mapped.append(version_name)
            metadata["deployment_dataset_versions"] = sorted(mapped)
            matched.metadata_json = metadata
            await session.flush()
    return matched


async def _ensure_manifest(
    session,
    settings,
    *,
    asset: Asset,
    version: AssetVersion,
    manifest_key: str,
    scope: str,
    samples: list[dict],
    parent_id=None,
) -> tuple[DatasetManifest, bool]:
    existing = await session.scalar(
        select(DatasetManifest).where(
            DatasetManifest.dataset_version_id == version.id,
            DatasetManifest.manifest_key == manifest_key,
        )
    )
    if existing is not None:
        return existing, False
    if scope == "full":
        existing_full = await session.scalar(
            select(DatasetManifest).where(
                DatasetManifest.dataset_version_id == version.id,
                DatasetManifest.scope == "full",
            )
        )
        if existing_full is not None:
            return existing_full, False
    body = {
        "dataset_key": asset.asset_key,
        "name": asset.name,
        "version": version.version,
        "manifest_key": manifest_key,
        "scope": scope,
        "parent_id": str(parent_id) if parent_id else None,
        "samples": samples,
    }
    raw = canonical_manifest(body)
    digest = hashlib.sha256(raw).hexdigest()
    object_key = f"dataset-manifests/{digest}.json"
    await asyncio.to_thread(write_manifest, settings, object_key, raw)
    row = DatasetManifest(
        dataset_version_id=version.id,
        manifest_key=manifest_key,
        scope=scope,
        parent_id=parent_id,
        sha256=digest,
        object_key=object_key,
        sample_count=len(samples),
    )
    session.add(row)
    await session.flush()
    return row, True


def _profile_contract_matches(existing: dict | None, declared: dict | None) -> bool:
    """判断已有默认 Profile 是否可复用于本次部署登记。

    自动登记按数据集/全量清单作用域复用；同一清单的历史 Profile 可能指向
    不同的 scorer（例如 MMMU 数据集复用 GPQA 评分器），因此复用前必须核对
    工具族与评分器身份。版本或哈希漂移仍交由预检提示，不在此处阻塞。
    """
    if not isinstance(declared, dict) or not declared:
        return True
    current = existing or {}
    return (
        str(current.get("family") or "") == str(declared.get("family") or "")
        and str(current.get("scorer_reference") or "")
        == str(declared.get("scorer_reference") or "")
    )


async def _ensure_profile(
    session,
    deployment,
    *,
    asset: Asset,
    full: DatasetManifest,
    lite: DatasetManifest | None,
    entry: dict | None = None,
) -> EvaluationProfile | None:
    metadata = catalog_metadata(entry)
    dataset_name = str(
        metadata.get("profile_dataset_name")
        or metadata.get("dataset_name")
        or PROFILE_DATASET_NAMES.get(asset.asset_key)
        or asset.name
    )
    family = str(
        metadata.get("family")
        or SCENARIO_FAMILIES.get(str(deployment.scenario))
        or deployment.scenario
        or ""
    )
    if not dataset_name or not family:
        return None
    existing = await session.scalar(
        select(EvaluationProfile)
        .where(
            EvaluationProfile.dataset_name == dataset_name,
            EvaluationProfile.full_manifest_id == full.id,
            EvaluationProfile.compilation_id.is_(None),
            EvaluationProfile.contract["family"].astext == family,
        )
        .order_by(EvaluationProfile.created_at.desc(), EvaluationProfile.id)
        .limit(1)
    )
    if existing is not None and _profile_contract_matches(
        existing.contract, metadata.get("contract")
    ):
        return existing
    prior = await session.scalar(
        select(EvaluationProfile)
        .where(
            EvaluationProfile.dataset_name == dataset_name,
            EvaluationProfile.contract["family"].astext == family,
        )
        .order_by(EvaluationProfile.created_at.desc(), EvaluationProfile.id)
        .limit(1)
    )
    declared_contract = metadata.get("contract")
    contract = (
        dict(declared_contract)
        if isinstance(declared_contract, dict)
        else dict(prior.contract)
        if prior
        else DEFAULT_CONTRACTS.get((dataset_name, family))
    )
    if contract is None:
        return None
    slug = dataset_name.lower().replace(" ", "-")
    profile_key = str(metadata.get("profile_key") or f"deploy-{family}-{slug}")
    # 把工具契约身份纳入版本，避免修正后的默认 Profile 与同一清单的旧版
    # manifest-<sha> 版本冲突。
    contract_digest = hashlib.sha256(canonical_manifest(contract)).hexdigest()
    version = f"manifest-{full.sha256[:16]}-{contract_digest[:8]}"
    existing_key = await session.scalar(
        select(EvaluationProfile).where(
            EvaluationProfile.profile_key == profile_key,
            EvaluationProfile.version == version,
        )
    )
    if existing_key is not None:
        return existing_key
    payload = {
        "profile_key": profile_key,
        "version": version,
        "dataset_name": dataset_name,
        "full_manifest_id": str(full.id),
        "lite_manifest_id": str(lite.id) if lite is not None else None,
        "tool": contract,
    }
    digest = hashlib.sha256(canonical_manifest(payload)).hexdigest()
    row = EvaluationProfile(
        compilation_id=None,
        profile_key=profile_key,
        version=version,
        dataset_name=dataset_name,
        full_manifest_id=full.id,
        lite_manifest_id=lite.id if lite is not None else None,
        contract=contract,
        sha256=digest,
    )
    session.add(row)
    await session.flush()
    return row


async def ensure_deployed_dataset_catalog(
    session,
    settings,
    deployment,
    component,
    entry: dict | None,
) -> dict:
    """数据集组件成功后将资产条目登记为可用的样本范围与默认 Profile。"""
    if settings is None or not isinstance(entry, dict):
        return {}
    if str(component.dataset_version or "") != str(entry.get("dataset_version") or ""):
        return {}
    samples = manifest_samples(entry)
    if not samples:
        return {}
    asset = await _catalog_asset(session, str(entry.get("dataset_key") or ""), entry)
    if asset is None:
        return {}
    version = await _catalog_version(session, asset, entry)
    full, created_full = await _ensure_manifest(
        session,
        settings,
        asset=asset,
        version=version,
        manifest_key="full",
        scope="full",
        samples=samples,
    )
    lite = None
    if created_full and len(samples) > 1:
        existing_lite = await session.scalar(
            select(DatasetManifest).where(
                DatasetManifest.dataset_version_id == version.id,
                DatasetManifest.scope == "lite",
            )
        )
        if existing_lite is None:
            lite, _ = await _ensure_manifest(
                session,
                settings,
                asset=asset,
                version=version,
                manifest_key="lite-1",
                scope="lite",
                samples=samples[:1],
                parent_id=full.id,
            )
        else:
            lite = existing_lite
    if lite is None:
        lite = await session.scalar(
            select(DatasetManifest)
            .where(
                DatasetManifest.dataset_version_id == version.id,
                DatasetManifest.scope == "lite",
            )
            .order_by(DatasetManifest.created_at.desc(), DatasetManifest.id)
            .limit(1)
        )
    profile = await _ensure_profile(
        session, deployment, asset=asset, full=full, lite=lite, entry=entry
    )
    return {
        "dataset_key": asset.asset_key,
        "version": version.version,
        "full_manifest_id": str(full.id),
        "full_sha256": full.sha256,
        "lite_manifest_id": str(lite.id) if lite is not None else None,
        "profile_id": str(profile.id) if profile is not None else None,
        "created_full": created_full,
    }
