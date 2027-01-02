//! Independently supplied local digest anchors. No public release catalog is implied.
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{collections::HashSet, fs, io::Read, path::Path};
use url::Url;

const MAX_MANIFEST: u64 = 1024 * 1024;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ManifestLocation {
    pub location: String,
    pub sha256: String,
    pub bytes: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Trust {
    pub schema_version: u32,
    pub application_version: String,
    pub target: String,
    pub manifest: ManifestLocation,
    pub artifact_base: String,
    pub allowed_hosts: Vec<String>,
    pub development: bool,
}

impl Trust {
    pub fn load(path: &Path, requested: &str, development: bool) -> Result<Self> {
        safe_filename(requested).context("Invalid requested application release")?;
        ensure!(
            requested.bytes().next().is_some_and(|b| b.is_ascii_digit()),
            "Requested release must be pinned; floating release names are unsupported"
        );
        let mut bytes = Vec::new();
        fs::File::open(path)
            .context("Cannot open independently trusted descriptor")?
            .take(MAX_MANIFEST + 1)
            .read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 <= MAX_MANIFEST,
            "Trust descriptor exceeds 1 MiB"
        );
        let mut trust: Self = serde_json::from_slice(&bytes).context("Invalid trust descriptor")?;
        ensure!(
            trust.schema_version == 1,
            "Unsupported trust descriptor schema"
        );
        safe_filename(&trust.application_version)?;
        ensure!(
            trust.application_version == requested,
            "Trust descriptor release differs from requested release"
        );
        ensure!(
            trust.target == host_target()?,
            "Trust descriptor target differs from host"
        );
        ensure!(
            !trust.development || development,
            "Development trust descriptor requires --development"
        );
        ensure!(
            is_sha256(&trust.manifest.sha256),
            "Invalid trusted manifest SHA-256"
        );
        ensure!(
            trust.manifest.bytes > 0 && trust.manifest.bytes <= MAX_MANIFEST,
            "Invalid trusted manifest byte length"
        );
        let mut hosts = HashSet::new();
        for host in &trust.allowed_hosts {
            ensure!(
                !host.is_empty()
                    && host == &host.to_ascii_lowercase()
                    && host
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-')
                    && !host.starts_with('.')
                    && !host.ends_with('.')
                    && !host.contains("..")
                    && hosts.insert(host),
                "Invalid or duplicate allowed host"
            );
        }
        let parent = path
            .canonicalize()?
            .parent()
            .context("Trust descriptor has no parent")?
            .to_path_buf();
        trust.manifest.location = resolve_location(
            &parent,
            &trust.manifest.location,
            &trust.allowed_hosts,
            false,
        )?;
        trust.artifact_base =
            resolve_location(&parent, &trust.artifact_base, &trust.allowed_hosts, true)?;
        Ok(trust)
    }
}

pub fn host_target() -> Result<&'static str> {
    match (std::env::consts::OS, std::env::consts::ARCH) {
        ("windows", "x86_64") => Ok("windows-x64"),
        ("linux", "x86_64") => Ok("linux-x64"),
        ("macos", "x86_64") => Ok("macos-x64"),
        ("macos", "aarch64") => Ok("macos-arm64"),
        _ => bail!("No managed release supports this host platform and architecture"),
    }
}

fn resolve_location(parent: &Path, value: &str, hosts: &[String], base: bool) -> Result<String> {
    ensure!(
        !value.is_empty() && !value.chars().any(char::is_control),
        "Empty or invalid trusted location"
    );
    if value.starts_with("https:") || value.contains("://") {
        let mut url = https_url(value)?;
        ensure!(
            hosts
                .iter()
                .any(|host| Some(host.as_str()) == url.host_str()),
            "Trusted location host is not allowed"
        );
        if base {
            ensure!(
                url.query().is_none(),
                "Artifact base cannot contain a query"
            );
            if !url.path().ends_with('/') {
                url.set_path(&format!("{}/", url.path()));
            }
        }
        Ok(url.to_string())
    } else {
        ensure!(
            !value.starts_with("http:") && !value.starts_with("file:"),
            "Only HTTPS or local paths are supported"
        );
        let path = Path::new(value);
        Ok(if path.is_absolute() {
            path.to_path_buf()
        } else {
            parent.join(path)
        }
        .to_str()
        .context("Trusted local location is not Unicode")?
        .to_owned())
    }
}

pub fn https_url(value: &str) -> Result<Url> {
    let url = Url::parse(value).context("Invalid HTTPS URL")?;
    let authority = value
        .split_once("://")
        .map(|(_, rest)| rest.split(['/', '?', '#']).next().unwrap_or(""));
    ensure!(
        url.scheme() == "https"
            && url.host_str().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.fragment().is_none()
            && authority.is_some_and(|part| !part.contains('@')),
        "URLs require HTTPS, a host, no credentials and no fragment"
    );
    Ok(url)
}

/// A single portable filename, never a URL, device name, or path.
pub fn safe_filename(value: &str) -> Result<()> {
    ensure!(
        !value.is_empty()
            && value != "."
            && value != ".."
            && !value.contains(['/', '\\', ':', '?', '*', '"', '<', '>', '|'])
            && !value.chars().any(char::is_control)
            && !value.ends_with(['.', ' '])
            && !value.starts_with(' '),
        "Unsafe filename or release: {value:?}"
    );
    let stem = value.split('.').next().unwrap_or("").to_ascii_uppercase();
    ensure!(
        !matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
            && !(stem.len() == 4
                && (stem.starts_with("COM") || stem.starts_with("LPT"))
                && stem.as_bytes()[3].is_ascii_digit()),
        "Reserved Windows filename"
    );
    Ok(())
}

fn portable_path(value: &str) -> Result<()> {
    ensure!(!value.is_empty(), "Empty runtime path");
    for piece in value.split('/') {
        safe_filename(piece)?;
    }
    Ok(())
}

pub fn is_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    pub kind: String,
    pub filename: String,
    pub content_type: String,
    pub bytes: u64,
    pub sha256: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Components {
    pub cli: String,
    pub backend: String,
    pub frontend: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Python {
    pub version: String,
    pub abi: String,
    pub distribution: Value,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Node {
    pub version_range: String,
    pub tested: Vec<String>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rust {
    pub compiler: String,
    pub target: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Compatibility {
    pub os: String,
    pub arch: String,
    pub baseline: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Locks {
    pub filename: String,
    pub sha256: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Release {
    pub schema_version: u32,
    pub application_version: String,
    pub target: String,
    pub source_revision: String,
    pub source_dirty: bool,
    pub source_sha256: String,
    pub components: Components,
    pub python: Python,
    pub node: Node,
    pub rust: Rust,
    pub compatibility: Compatibility,
    pub runtime_manifest: crate::packaged::Manifest,
    pub artifacts: Vec<Artifact>,
    pub locks: Locks,
    #[serde(skip)]
    manifest_sha256: String,
}

fn version(value: &str) -> Result<[u32; 3]> {
    let pieces: Vec<_> = value.split('.').collect();
    ensure!(
        pieces.len() == 3
            && pieces
                .iter()
                .all(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())),
        "Expected exact three-component version"
    );
    Ok([pieces[0].parse()?, pieces[1].parse()?, pieces[2].parse()?])
}

fn decoded_url_filename(url: &Url) -> Result<String> {
    let encoded = url
        .path_segments()
        .and_then(|mut segments| segments.next_back())
        .context("Managed Python URL has no filename")?
        .as_bytes();
    let mut decoded = Vec::new();
    let mut index = 0;
    while index < encoded.len() {
        if encoded[index] == b'%' {
            ensure!(index + 2 < encoded.len(), "Invalid URL filename escape");
            let high = (encoded[index + 1] as char)
                .to_digit(16)
                .context("Invalid URL filename escape")?;
            let low = (encoded[index + 2] as char)
                .to_digit(16)
                .context("Invalid URL filename escape")?;
            decoded.push((high * 16 + low) as u8);
            index += 3;
        } else {
            decoded.push(encoded[index]);
            index += 1;
        }
    }
    String::from_utf8(decoded).context("Invalid managed Python URL filename")
}

impl Release {
    pub fn parse(bytes: &[u8], trust: &Trust) -> Result<Self> {
        ensure!(
            bytes.len() as u64 == trust.manifest.bytes && bytes.len() as u64 <= MAX_MANIFEST,
            "Release manifest byte length differs from trusted descriptor"
        );
        let digest = hex(&Sha256::digest(bytes));
        ensure!(
            digest == trust.manifest.sha256,
            "Release manifest SHA-256 differs from trusted descriptor"
        );
        let mut release: Self =
            serde_json::from_slice(bytes).context("Invalid release manifest")?;
        ensure!(
            release.schema_version == 1,
            "Unsupported release manifest schema"
        );
        safe_filename(&release.application_version)?;
        ensure!(
            release.application_version == trust.application_version,
            "Release application version differs from trust anchor"
        );
        ensure!(
            release.target == trust.target && release.target == host_target()?,
            "Release target differs from trust anchor or host"
        );
        ensure!(
            !release.source_dirty || trust.development,
            "Dirty development release requires a development trust descriptor"
        );
        ensure!(
            (40..=64).contains(&release.source_revision.len())
                && release
                    .source_revision
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                && is_sha256(&release.source_sha256),
            "Invalid release source identity"
        );
        let (os, arch, rust) = match release.target.as_str() {
            "windows-x64" => ("windows", "x86_64", "x86_64-pc-windows-msvc"),
            "linux-x64" => ("linux", "x86_64", "x86_64-unknown-linux-gnu"),
            "macos-x64" => ("macos", "x86_64", "x86_64-apple-darwin"),
            "macos-arm64" => ("macos", "aarch64", "aarch64-apple-darwin"),
            _ => bail!("Unsupported release target"),
        };
        ensure!(
            release.compatibility.os == os
                && release.compatibility.arch == arch
                && release.rust.target == rust
                && !release.rust.compiler.trim().is_empty()
                && !release.compatibility.baseline.trim().is_empty(),
            "Release platform metadata mismatch"
        );
        for v in [
            &release.components.cli,
            &release.components.backend,
            &release.components.frontend,
        ] {
            safe_filename(v)?;
        }
        let python = version(&release.python.version)?;
        ensure!(
            python[0] == 3 && release.python.abi == format!("cp{}{}", python[0], python[1]),
            "Python ABI mismatch"
        );
        let bounds = release
            .node
            .version_range
            .strip_prefix(">=")
            .context("Node range requires explicit lower bound")?
            .split_once(" <")
            .context("Node range requires explicit upper bound")?;
        let lower = version(bounds.0)?;
        let upper = if bounds.1.contains('.') {
            version(bounds.1)?
        } else {
            [bounds.1.parse()?, 0, 0]
        };
        ensure!(
            lower >= [22, 13, 0] && lower < upper && !release.node.tested.is_empty(),
            "Invalid supported Node range"
        );
        for tested in &release.node.tested {
            let v = version(tested)?;
            ensure!(v >= lower && v < upper, "Tested Node version outside range");
        }
        let runtime = &release.runtime_manifest;
        ensure!(
            runtime.schema_version == 1
                && runtime.application_version == release.application_version
                && runtime.os == os
                && runtime.arch == arch
                && runtime.python.version == release.python.version
                && runtime.backend.version == release.components.backend
                && runtime.frontend.version == release.components.frontend,
            "Packaged runtime metadata differs from release"
        );
        ensure!(
            runtime.node_major >= 22
                && release
                    .node
                    .tested
                    .iter()
                    .any(|v| version(v).is_ok_and(|v| v[0] == runtime.node_major)),
            "Runtime Node major lacks tested version"
        );
        ensure!(
            runtime.backend.factory == "mlstudio.main:create_app"
                && runtime.backend.port > 0
                && runtime.frontend.port > 0
                && runtime.backend.port != runtime.frontend.port
                && runtime.frontend.api_base_url
                    == format!("http://127.0.0.1:{}/api/v1", runtime.backend.port),
            "Invalid runtime service configuration"
        );
        for path in [
            &runtime.python.executable,
            &runtime.backend.resources,
            &runtime.frontend.entry,
            &runtime.control.bridge,
            &runtime.control.node_signals,
        ] {
            portable_path(path)?;
        }
        ensure!(
            runtime.frontend.entry.ends_with("/server.js"),
            "Frontend entry must be standalone server.js"
        );
        ensure!(
            runtime.python.executable
                == if os == "windows" {
                    "env/Scripts/python.exe"
                } else {
                    "env/bin/python"
                },
            "Unexpected prepared Python executable"
        );
        let mut names = HashSet::new();
        let mut kinds = HashSet::new();
        for artifact in &release.artifacts {
            safe_filename(&artifact.filename)?;
            ensure!(
                names.insert(artifact.filename.to_ascii_lowercase())
                    && kinds.insert(artifact.kind.as_str()),
                "Duplicate artifact filename or kind"
            );
            ensure!(
                artifact.bytes > 0
                    && artifact.bytes <= 4 * 1024 * 1024 * 1024
                    && is_sha256(&artifact.sha256),
                "Invalid artifact size or SHA-256"
            );
            let (mime, suffix) = match artifact.kind.as_str() {
                "cli" | "application" | "wheelhouse" => ("application/zip", ".zip"),
                "backend-wheel" => ("application/zip", ".whl"),
                "lock" | "licenses" => ("application/json", ".json"),
                "python" => ("application/gzip", ".tar.gz"),
                _ => bail!("Unexpected artifact kind"),
            };
            ensure!(
                artifact.content_type == mime && artifact.filename.ends_with(suffix),
                "Artifact filename/content type mismatch"
            );
        }
        ensure!(
            kinds.len() == 7,
            "Release requires exactly seven artifact kinds"
        );
        let lock = release.artifact("lock")?;
        ensure!(
            release.locks.filename == lock.filename && release.locks.sha256 == lock.sha256,
            "Release lock differs from artifact"
        );
        let distribution = release
            .python
            .distribution
            .as_object()
            .context("Missing managed Python distribution metadata")?;
        let managed = release.artifact("python")?;
        for (key, expected) in [
            ("filename", managed.filename.as_str()),
            ("sha256", managed.sha256.as_str()),
            ("version", release.python.version.as_str()),
            ("abi", release.python.abi.as_str()),
        ] {
            ensure!(
                distribution.get(key).and_then(Value::as_str) == Some(expected),
                "Managed Python {key} differs from release"
            );
        }
        ensure!(
            distribution.get("bytes").and_then(Value::as_u64) == Some(managed.bytes),
            "Managed Python length differs from artifact"
        );
        let upstream = distribution
            .get("url")
            .and_then(Value::as_str)
            .context("Missing managed Python URL")?;
        let url = https_url(upstream)?;
        ensure!(
            !url.path().contains("/latest/") && url.query().is_none(),
            "Managed Python URL must be pinned"
        );
        ensure!(
            decoded_url_filename(&url)? == managed.filename,
            "Managed Python URL filename differs from artifact"
        );
        let executable = distribution
            .get("executable")
            .and_then(Value::as_str)
            .context("Missing managed Python executable")?;
        portable_path(executable)?;
        let expected_executable = if os == "windows" {
            "python/python.exe".to_owned()
        } else {
            format!("python/bin/python{}.{}", python[0], python[1])
        };
        ensure!(
            executable == expected_executable,
            "Managed Python executable differs from target contract"
        );
        release.manifest_sha256 = digest;
        Ok(release)
    }

    pub fn artifact(&self, kind: &str) -> Result<&Artifact> {
        self.artifacts
            .iter()
            .find(|a| a.kind == kind)
            .with_context(|| format!("Release is missing artifact {kind}"))
    }
    pub fn id(&self) -> String {
        self.manifest_sha256.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    // Contract-shaped fixture mirrors Commit03, including independent component versions.
    fn fixture() -> (Value, Trust) {
        let target = host_target().unwrap();
        let (os, arch, rust) = match target {
            "windows-x64" => ("windows", "x86_64", "x86_64-pc-windows-msvc"),
            "linux-x64" => ("linux", "x86_64", "x86_64-unknown-linux-gnu"),
            "macos-x64" => ("macos", "x86_64", "x86_64-apple-darwin"),
            _ => ("macos", "aarch64", "aarch64-apple-darwin"),
        };
        let sha = "a".repeat(64);
        let mut artifacts = Vec::new();
        for (kind, name, mime) in [
            ("cli", "cli.zip", "application/zip"),
            ("application", "application.zip", "application/zip"),
            ("wheelhouse", "wheelhouse.zip", "application/zip"),
            (
                "backend-wheel",
                "mlstudio-0.2.0-py3-none-any.whl",
                "application/zip",
            ),
            ("lock", "lock.json", "application/json"),
            ("licenses", "THIRD_PARTY.json", "application/json"),
            ("python", "python.tar.gz", "application/gzip"),
        ] {
            artifacts.push(
                json!({"kind":kind,"filename":name,"content_type":mime,"bytes":1,"sha256":sha}),
            );
        }
        let value = json!({
            "schema_version":1,"application_version":"0.6.0","target":target,
            "source_revision":"b".repeat(40),"source_dirty":true,"source_sha256":sha,
            "components":{"cli":"0.5.0","backend":"0.2.0","frontend":"0.2.0"},
            "python":{"version":"3.14.2","abi":"cp314","distribution":{
                "filename":"python.tar.gz","sha256":sha,"bytes":1,"version":"3.14.2","abi":"cp314",
                "url":"https://example.com/releases/20251217/python.tar.gz",
                "executable":if os == "windows" {"python/python.exe"} else {"python/bin/python3.14"},
                "license_obligations":"Preserve notices"}},
            "node":{"version_range":">=24.13.0 <25","tested":["24.13.0"]},
            "rust":{"compiler":"rustc 1.99.1","target":rust},
            "compatibility":{"os":os,"arch":arch,"baseline":"native candidate"},
            "locks":{"filename":"lock.json","sha256":sha},"artifacts":artifacts,
            "runtime_manifest":{"schema_version":1,"application_version":"0.6.0","os":os,"arch":arch,
                "python":{"version":"3.14.2","executable":if os == "windows" {"env/Scripts/python.exe"} else {"env/bin/python"}},
                "node_major":24,"backend":{"version":"0.2.0","factory":"mlstudio.main:create_app","resources":"app/backend","port":18000},
                "frontend":{"version":"0.2.0","entry":"app/frontend/server.js","port":13000,"api_base_url":"http://127.0.0.1:18000/api/v1"},
                "control":{"bridge":"app/cli/bridge.py","node_signals":"app/cli/node-signals.cjs"}}});
        let trust = Trust {
            schema_version: 1,
            application_version: "0.6.0".into(),
            target: target.into(),
            manifest: ManifestLocation {
                location: "release.json".into(),
                sha256: String::new(),
                bytes: 0,
            },
            artifact_base: ".".into(),
            allowed_hosts: vec![],
            development: true,
        };
        (value, trust)
    }
    fn parse(value: &Value, mut trust: Trust) -> Result<Release> {
        let bytes = serde_json::to_vec(value)?;
        trust.manifest.bytes = bytes.len() as u64;
        trust.manifest.sha256 = hex(&Sha256::digest(&bytes));
        Release::parse(&bytes, &trust)
    }
    #[test]
    fn trusted_development_release_and_independent_versions() {
        let (v, t) = fixture();
        let release = parse(&v, t).unwrap();
        assert_eq!(release.components.backend, "0.2.0");
        assert_eq!(release.id().len(), 64);
    }
    #[test]
    fn rejects_integrity_changes_before_parsing() {
        let (v, mut t) = fixture();
        let bytes = serde_json::to_vec(&v).unwrap();
        t.manifest.bytes = bytes.len() as u64;
        t.manifest.sha256 = "0".repeat(64);
        assert!(Release::parse(&bytes, &t).is_err());
        t.manifest.sha256 = hex(&Sha256::digest(&bytes));
        t.manifest.bytes += 1;
        assert!(Release::parse(&bytes, &t).is_err());
    }
    #[test]
    fn rejects_semantic_substitutions_even_with_new_digest() {
        let (v, t) = fixture();
        for (pointer, replacement) in [
            ("/schema_version", json!(2)),
            ("/application_version", json!("0.7.0")),
            ("/source_sha256", json!("x".repeat(64))),
            ("/python/abi", json!("cp313")),
            ("/runtime_manifest/backend/version", json!("9.0.0")),
            ("/artifacts/0/filename", json!("../cli.zip")),
            ("/artifacts/0/kind", json!("python")),
            ("/python/distribution/bytes", json!(2)),
            (
                "/python/distribution/url",
                json!("https://example.com/releases/20251217/substitute.tar.gz"),
            ),
            ("/python/distribution/executable", json!("../python.exe")),
            ("/locks/sha256", json!("0".repeat(64))),
            ("/node/tested/0", json!("25.0.0")),
        ] {
            let mut changed = v.clone();
            *changed.pointer_mut(pointer).unwrap() = replacement;
            assert!(parse(&changed, t.clone()).is_err(), "accepted {pointer}");
        }
        let mut production = t;
        production.development = false;
        assert!(parse(&v, production).is_err());
    }
    #[test]
    fn safe_names_and_urls() {
        for name in [
            "..",
            "../release",
            "x/y",
            "C:release",
            "NUL.json",
            "a.",
            "a ",
            "x\\y",
        ] {
            assert!(safe_filename(name).is_err());
        }
        for url in [
            "http://example.com/a",
            "https://user:secret@example.com/a",
            "https://example.com/a#fragment",
        ] {
            assert!(https_url(url).is_err());
        }
        assert!(https_url("https://example.com/version/release.json").is_ok());
    }
    #[test]
    fn strict_duplicate_fields_rejected() {
        let (v, mut t) = fixture();
        let bytes = serde_json::to_string(&v)
            .unwrap()
            .replacen("{", "{\"schema_version\":1,", 1)
            .into_bytes();
        t.manifest.bytes = bytes.len() as u64;
        t.manifest.sha256 = hex(&Sha256::digest(&bytes));
        assert!(Release::parse(&bytes, &t).is_err());
    }
    #[test]
    fn descriptor_binds_local_paths_development_and_host() {
        let dir = std::env::temp_dir().join(format!("mls-trust-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&dir).unwrap();
        let descriptor = dir.join("trust.json");
        let (_, mut t) = fixture();
        t.manifest.bytes = 1;
        t.manifest.sha256 = "a".repeat(64);
        fs::write(&descriptor, serde_json::to_vec(&t).unwrap()).unwrap();
        assert!(Trust::load(&descriptor, "0.6.0", false).is_err());
        let loaded = Trust::load(&descriptor, "0.6.0", true).unwrap();
        assert!(Path::new(&loaded.manifest.location).is_absolute());
        assert!(Trust::load(&descriptor, "0.7.0", true).is_err());
        assert!(Trust::load(&descriptor, "../0.6.0", true).is_err());
        t.target = "unsupported".into();
        fs::write(&descriptor, serde_json::to_vec(&t).unwrap()).unwrap();
        assert!(Trust::load(&descriptor, "0.6.0", true).is_err());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    #[ignore = "optional development-candidate diagnostic; requires MLS_ARCHIVE_CANDIDATE_DIR"]
    fn actual_local_development_candidate() {
        // Mandatory release acceptance uses freshly built native archives in CI.
        // This diagnostic never silently succeeds when its external input is absent.
        let directory = std::env::var_os("MLS_ARCHIVE_CANDIDATE_DIR")
            .expect("Set MLS_ARCHIVE_CANDIDATE_DIR to a native dirty development candidate");
        let bytes = fs::read(Path::new(&directory).join("release.json"))
            .expect("Development candidate release.json must exist");
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["target"].as_str(), Some(host_target().unwrap()));
        let (_, mut trust) = fixture();
        trust.manifest.bytes = bytes.len() as u64;
        trust.manifest.sha256 = hex(&Sha256::digest(&bytes));
        let release = Release::parse(&bytes, &trust).unwrap();
        assert_eq!(release.python.version, "3.14.2");
        assert!(release.source_dirty);
        trust.development = false;
        assert!(Release::parse(&bytes, &trust).is_err());
    }
}
