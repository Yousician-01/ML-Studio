//! Bounded, validate-before-write extraction for the Commit 03 artifact contracts.
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
};
use zip::HasZipMetadata;
const MAX_ENTRIES: usize = 100_000;
const MAX_FILE: u64 = 1024 * 1024 * 1024;
const MAX_TOTAL: u64 = 4 * MAX_FILE;
const MAX_META: u64 = 16 * 1024 * 1024;
const MANIFEST: &str = "ARCHIVE-MANIFEST.json";
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Member {
    pub path: String,
    pub bytes: u64,
    pub sha256: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inventory {
    schema_version: u32,
    members: Vec<Member>,
}

fn name(value: &str, policy: bool, ca: bool) -> Result<()> {
    ensure!(
        !value.is_empty()
            && !value
                .chars()
                .any(|c| c.is_control() || "\\:<>\"|?*".contains(c)),
        "unsafe archive path: {value:?}"
    );
    for part in value.split('/') {
        ensure!(
            !matches!(part, "" | "." | "..") && !part.ends_with(['.', ' ']),
            "unsafe archive component"
        );
        let low = part.to_lowercase();
        let base = low.split('.').next().unwrap();
        ensure!(
            !matches!(base, "con" | "prn" | "aux" | "nul")
                && !(base.len() == 4
                    && (base.starts_with("com") || base.starts_with("lpt"))
                    && base.as_bytes()[3].is_ascii_digit()),
            "Windows device path"
        );
        if policy {
            ensure!(
                ![
                    ".git",
                    ".hg",
                    ".svn",
                    ".venv",
                    "venv",
                    "__pycache__",
                    ".pytest_cache",
                    ".mypy_cache",
                    ".ruff_cache",
                    ".aws",
                    ".ssh",
                    ".npmrc",
                    ".pypirc",
                    ".ds_store",
                    "thumbs.db"
                ]
                .contains(&low.as_str())
                    && !low.starts_with(".env"),
                "development/sensitive member"
            );
            ensure!(
                ![".pyc", ".pyo", ".pem", ".key"]
                    .iter()
                    .any(|s| low.ends_with(s))
                    || (ca && value == "certifi/cacert.pem"),
                "sensitive archive member"
            );
        }
    }
    Ok(())
}
fn unique(entries: &[(String, bool)], policy: bool, ca: bool) -> Result<()> {
    unique_case(entries, policy, ca, true)
}
fn unique_case(
    entries: &[(String, bool)],
    policy: bool,
    ca: bool,
    insensitive: bool,
) -> Result<()> {
    let key = |s: &str| {
        if insensitive {
            s.to_uppercase().to_lowercase()
        } else {
            s.to_owned()
        }
    };
    ensure!(entries.len() <= MAX_ENTRIES, "archive entry limit exceeded");
    let mut nodes = BTreeMap::new();
    let mut spellings = BTreeMap::new();
    for (n, dir) in entries {
        name(n, policy, ca)?;
        let folded = key(n);
        ensure!(
            nodes.insert(folded, *dir).is_none(),
            "duplicate/case-colliding archive member"
        );
        let parts: Vec<_> = n.split('/').collect();
        for i in 1..=parts.len() {
            let prefix = parts[..i].join("/");
            if let Some(old) = spellings.insert(key(&prefix), prefix.clone()) {
                ensure!(old == prefix, "case-colliding directory prefix");
            }
        }
    }
    for (n, _) in entries {
        let parts: Vec<_> = n.split('/').collect();
        for i in 1..parts.len() {
            ensure!(
                nodes.get(&key(&parts[..i].join("/"))) != Some(&false),
                "file/directory conflict"
            );
        }
    }
    Ok(())
}
fn budget(sizes: impl Iterator<Item = u64>) -> Result<()> {
    let mut total = 0u64;
    for size in sizes {
        ensure!(size <= MAX_FILE, "archive single-file limit exceeded");
        total = total.checked_add(size).context("archive size overflow")?;
        ensure!(total <= MAX_TOTAL, "archive expanded-size limit exceeded");
    }
    Ok(())
}
fn regular(path: &Path, directory: bool) -> Result<fs::Metadata> {
    let m = fs::symlink_metadata(path).with_context(|| format!("inspect {}", path.display()))?;
    ensure!(
        !m.file_type().is_symlink(),
        "symlink forbidden: {}",
        path.display()
    );
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        ensure!(
            m.file_attributes() & 0x400 == 0,
            "reparse point forbidden: {}",
            path.display()
        );
    }
    ensure!(
        if directory { m.is_dir() } else { m.is_file() },
        "unexpected filesystem object: {}",
        path.display()
    );
    Ok(m)
}
fn ancestors(path: &Path) -> Result<()> {
    for p in path.ancestors() {
        if !p.as_os_str().is_empty() {
            regular(p, true)?;
        }
    }
    Ok(())
}
fn fresh(destination: &Path) -> Result<PathBuf> {
    let absolute = if destination.is_absolute() {
        destination.to_owned()
    } else {
        std::env::current_dir()?.join(destination)
    };
    ensure!(
        !absolute.components().any(|c| matches!(
            c,
            std::path::Component::ParentDir | std::path::Component::CurDir
        )),
        "noncanonical destination"
    );
    ensure!(
        fs::symlink_metadata(&absolute).is_err_and(|e| e.kind() == io::ErrorKind::NotFound),
        "extraction requires a fresh owned destination"
    );
    let parent = absolute.parent().context("missing destination parent")?;
    ancestors(parent)?;
    let canonical = parent.canonicalize()?;
    let rooted = canonical.join(absolute.file_name().context("missing destination name")?);
    Ok(rooted)
}
fn target(root: &Path, n: &str) -> Result<PathBuf> {
    let p = root.join(n);
    let parent = p.parent().context("missing member parent")?;
    fs::create_dir_all(parent)?;
    ancestors(parent)?;
    ensure!(
        parent.canonicalize()?.starts_with(root),
        "member escaped extraction root"
    );
    Ok(p)
}
fn digest(mut src: impl Read, expected: u64) -> Result<(String, Vec<u8>)> {
    let mut hash = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    let mut total = 0u64;
    loop {
        let n = src.read(&mut buf)?;
        if n == 0 {
            break;
        }
        total += n as u64;
        ensure!(total <= expected, "expanded length exceeds declaration");
        hash.update(&buf[..n]);
    }
    ensure!(total == expected, "member length mismatch");
    let bytes = hash.finalize().to_vec();
    Ok((format!("{:x}", Sha256Output(&bytes)), bytes))
}
// Formatting a digest without allocating one string per byte.
struct Sha256Output<'a>(&'a [u8]);
impl std::fmt::LowerHex for Sha256Output<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        for b in self.0 {
            write!(f, "{b:02x}")?;
        }
        Ok(())
    }
}
fn check_member(m: &Member) -> Result<()> {
    name(&m.path, true, false)?;
    ensure!(
        m.sha256.len() == 64
            && m.sha256
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "invalid member SHA-256"
    );
    ensure!(m.bytes <= MAX_FILE, "member too large");
    Ok(())
}
fn zip_entries<R: Read + Seek>(
    z: &mut zip::ZipArchive<R>,
    directories: bool,
    ca: bool,
) -> Result<Vec<(String, bool)>> {
    ensure!(z.len() <= MAX_ENTRIES, "archive entry limit exceeded");
    let mut result = Vec::new();
    let mut sizes = Vec::new();
    for i in 0..z.len() {
        let f = z.by_index(i)?;
        let dir = f.is_dir();
        let mode = f.unix_mode().unwrap_or(0) & 0o170000;
        ensure!(
            !f.encrypted()
                && f.get_metadata().external_attributes & 0x400 == 0
                && (f.get_metadata().external_attributes & 0x10 == 0 || dir)
                && (mode == 0 || mode == if dir { 0o040000 } else { 0o100000 })
                && (!dir || directories),
            "ZIP links/special files/encryption forbidden"
        );
        ensure!(!dir || f.size() == 0, "nonempty ZIP directory");
        result.push((
            if dir {
                f.name()?.trim_end_matches('/').to_owned()
            } else {
                f.name()?.into_owned()
            },
            dir,
        ));
        sizes.push(f.size());
    }
    unique(&result, true, ca)?;
    budget(sizes.into_iter())?;
    Ok(result)
}
/// All paths, metadata, inventory hashes and compressed data are validated before creating destination.
pub fn extract_zip(source: &Path, destination: &Path) -> Result<Vec<Member>> {
    let root = fresh(destination)?;
    let mut z = zip::ZipArchive::new(File::open(source)?)?;
    let entries = zip_entries(&mut z, false, false)?;
    let manifest: Inventory = {
        let f = z.by_name(MANIFEST).context("missing archive inventory")?;
        ensure!(f.size() <= MAX_META, "archive inventory too large");
        serde_json::from_reader(f)?
    };
    ensure!(
        manifest.schema_version == 1,
        "unsupported archive inventory"
    );
    let members = manifest.members;
    unique(
        &members
            .iter()
            .map(|m| (m.path.clone(), false))
            .collect::<Vec<_>>(),
        true,
        false,
    )?;
    ensure!(
        members.windows(2).all(|w| w[0].path < w[1].path),
        "unsorted archive inventory"
    );
    let expected: BTreeSet<_> = members
        .iter()
        .map(|m| m.path.as_str())
        .chain(std::iter::once(MANIFEST))
        .collect();
    ensure!(
        expected.len() == members.len() + 1
            && expected == entries.iter().map(|(n, _)| n.as_str()).collect(),
        "archive inventory member mismatch"
    );
    for m in &members {
        check_member(m)?;
        let f = z.by_name(&m.path)?;
        ensure!(f.size() == m.bytes, "archive member length mismatch");
        ensure!(
            digest(f, m.bytes)?.0 == m.sha256,
            "archive member digest mismatch"
        );
    }
    fs::create_dir(&root)?;
    let root = root.canonicalize()?;
    for m in &members {
        let p = target(&root, &m.path)?;
        let mut out = OpenOptions::new().write(true).create_new(true).open(p)?;
        let mut src = z.by_name(&m.path)?;
        ensure!(
            io::copy(&mut src, &mut out)? == m.bytes,
            "extraction length mismatch"
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(
                root.join(&m.path),
                fs::Permissions::from_mode(if src.unix_mode().unwrap_or(0) & 0o111 != 0 {
                    0o755
                } else {
                    0o644
                }),
            )?;
        }
    }
    Ok(members)
}
/// Verify exactly the inventoried application payload, without following links.
pub fn verify_inventory(root: &Path, members: &[Member]) -> Result<()> {
    ancestors(root)?;
    unique(
        &members
            .iter()
            .map(|m| (m.path.clone(), false))
            .collect::<Vec<_>>(),
        true,
        false,
    )?;
    let expected: BTreeSet<_> = members.iter().map(|m| m.path.clone()).collect();
    let mut actual = BTreeSet::new();
    for item in walkdir::WalkDir::new(root).follow_links(false).min_depth(1) {
        let item = item?;
        let p = item.path();
        if item.file_type().is_dir() {
            regular(p, true)?;
        } else {
            regular(p, false)?;
            actual.insert(
                p.strip_prefix(root)?
                    .to_str()
                    .context("non-UTF8 installed path")?
                    .replace('\\', "/"),
            );
        }
    }
    ensure!(actual == expected, "installed inventory member mismatch");
    for m in members {
        check_member(m)?;
        let p = root.join(&m.path);
        ensure!(
            regular(&p, false)?.len() == m.bytes && digest(File::open(p)?, m.bytes)?.0 == m.sha256,
            "installed inventory hash/length mismatch: {}",
            m.path
        );
    }
    Ok(())
}
#[derive(Clone)]
struct TarMember {
    name: String,
    size: u64,
    kind: u8,
    link: Option<String>,
    #[cfg_attr(windows, allow(dead_code))]
    mode: u32,
}
fn link_target(n: &str, link: &str, symlink: bool) -> Result<String> {
    ensure!(
        !link.starts_with('/')
            && !link.contains(['\\', ':'])
            && !link.chars().any(char::is_control),
        "unsafe interpreter link"
    );
    let mut parts: Vec<&str> = if symlink {
        n.split('/').collect::<Vec<_>>()[..n.split('/').count() - 1].to_vec()
    } else {
        Vec::new()
    };
    for p in link.split('/') {
        match p {
            "" | "." => {}
            ".." => {
                ensure!(parts.pop().is_some(), "link escape");
            }
            _ => parts.push(p),
        }
    }
    let resolved = parts.join("/");
    name(&resolved, false, false)?;
    ensure!(
        resolved.starts_with("python/"),
        "interpreter link escapes Python root"
    );
    Ok(resolved)
}
fn resolve_file<'a>(start: &'a str, members: &'a BTreeMap<String, TarMember>) -> Result<&'a str> {
    let mut current = start;
    let mut visited = BTreeSet::new();
    loop {
        ensure!(visited.insert(current), "interpreter link cycle");
        let item = members
            .get(current)
            .context("missing interpreter link target")?;
        if item.kind == 0 {
            return Ok(current);
        }
        ensure!(
            item.kind == 2 || item.kind == 3,
            "directory links forbidden"
        );
        current = item.link.as_deref().context("missing link")?;
    }
}
// The pinned archives use ordinary tar headers only. Bound even gzip data after tar EOF;
// raw entries also prevent unbounded allocation for unsupported PAX/GNU metadata records.
struct Bounded<R> {
    inner: R,
    remaining: u64,
}
impl<R: Read> Read for Bounded<R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if out.is_empty() {
            return Ok(0);
        }
        if self.remaining == 0 {
            let mut extra = [0u8; 1];
            return if self.inner.read(&mut extra)? == 0 {
                Ok(0)
            } else {
                Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "interpreter decompressed-stream limit exceeded",
                ))
            };
        }
        let len = out
            .len()
            .min(self.remaining.min(usize::MAX as u64) as usize);
        let n = self.inner.read(&mut out[..len])?;
        self.remaining -= n as u64;
        Ok(n)
    }
}
/// Internal Unix file links are materialized as verified regular-file copies after regular extraction.
pub fn extract_python(source: &Path, destination: &Path) -> Result<()> {
    let root = fresh(destination)?;
    let mut source = File::open(source)?;
    let mut members = BTreeMap::new();
    let mut expanded = 0u64;
    {
        let decoder = Bounded {
            inner: flate2::read::GzDecoder::new(&mut source),
            remaining: MAX_TOTAL + MAX_ENTRIES as u64 * 1024 + MAX_META,
        };
        let mut tar = tar::Archive::new(decoder);
        for entry in tar.entries()?.raw(true) {
            let mut entry = entry?;
            ensure!(members.len() < MAX_ENTRIES, "interpreter entry limit");
            let n = String::from_utf8(entry.path_bytes().to_vec())?;
            let n = n.trim_end_matches('/').to_owned();
            name(&n, false, false)?;
            ensure!(
                n == "python" || n.starts_with("python/"),
                "interpreter member outside Python root"
            );
            let ty = entry.header().entry_type();
            let kind = if ty.is_file() {
                0
            } else if ty.is_dir() {
                1
            } else if ty.is_symlink() {
                2
            } else if ty.is_hard_link() {
                3
            } else {
                bail!("special interpreter member")
            };
            #[cfg(windows)]
            ensure!(kind < 2, "Windows interpreter links forbidden");
            let size = entry.size();
            ensure!(size <= MAX_FILE, "interpreter single-file limit");
            expanded = expanded
                .checked_add(size)
                .context("interpreter size overflow")?;
            ensure!(expanded <= MAX_TOTAL, "interpreter expanded-size limit");
            ensure!(kind == 0 || size == 0, "non-file interpreter data");
            let link = if kind >= 2 {
                Some(link_target(
                    &n,
                    std::str::from_utf8(
                        &entry
                            .link_name_bytes()
                            .context("missing interpreter link")?,
                    )?,
                    kind == 2,
                )?)
            } else {
                None
            };
            let mode = entry.header().mode()?;
            ensure!(
                members
                    .insert(
                        n.clone(),
                        TarMember {
                            name: n,
                            size,
                            kind,
                            link,
                            mode
                        }
                    )
                    .is_none(),
                "duplicate interpreter member"
            );
            io::copy(&mut entry, &mut io::sink())?;
        }
        // Reading through gzip EOF verifies its checksum, including after tar end markers.
        let mut decoder = tar.into_inner();
        io::copy(&mut decoder, &mut io::sink())?;
    }
    ensure!(!members.is_empty(), "empty interpreter archive");
    unique_case(
        &members
            .values()
            .map(|m| (m.name.clone(), m.kind == 1))
            .collect::<Vec<_>>(),
        false,
        false,
        !cfg!(target_os = "linux"),
    )?;
    budget(members.values().map(|m| m.size))?;
    let mut copy_total = members.values().map(|m| m.size).sum::<u64>();
    for m in members.values().filter(|m| m.kind >= 2) {
        let resolved = resolve_file(&m.name, &members)?;
        copy_total = copy_total
            .checked_add(members[resolved].size)
            .context("link expansion overflow")?;
        ensure!(
            copy_total <= MAX_TOTAL,
            "interpreter link expanded-size limit"
        );
    }
    fs::create_dir(&root)?;
    let root = root.canonicalize()?;
    source.seek(SeekFrom::Start(0))?;
    {
        let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(&mut source));
        for entry in tar.entries()?.raw(true) {
            let mut entry = entry?;
            let n = String::from_utf8(entry.path_bytes().to_vec())?;
            let m = &members[n.trim_end_matches('/')];
            if m.kind != 0 {
                continue;
            }
            let p = target(&root, &m.name)?;
            let mut out = OpenOptions::new().create_new(true).write(true).open(&p)?;
            ensure!(
                io::copy(&mut entry, &mut out)? == m.size,
                "interpreter extraction size mismatch"
            );
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&p, fs::Permissions::from_mode(m.mode & 0o777))?;
            }
        }
    }
    for m in members.values().filter(|m| m.kind == 1) {
        fs::create_dir_all(root.join(&m.name))?;
    }
    for m in members.values().filter(|m| m.kind >= 2) {
        let original = root.join(resolve_file(&m.name, &members)?);
        regular(&original, false)?;
        let p = target(&root, &m.name)?;
        let mut out = OpenOptions::new().create_new(true).write(true).open(&p)?;
        io::copy(&mut File::open(&original)?, &mut out)?;
        fs::set_permissions(p, fs::metadata(original)?.permissions())?;
    }
    Ok(())
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Lock {
    schema_version: u32,
    target: String,
    python_version: String,
    inputs_sha256: String,
    resolver: serde_json::Value,
    wheels: Vec<Wheel>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Wheel {
    name: String,
    version: String,
    filename: String,
    bytes: u64,
    sha256: String,
    url: String,
}
fn package_token(s: &str, version: bool) -> bool {
    !s.is_empty()
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes().all(|c| {
            c.is_ascii_alphanumeric()
                || if version {
                    b".!+_-".contains(&c)
                } else {
                    b"._-".contains(&c)
                }
        })
}
/// Validate a wheel's actual file set and every SHA-256 RECORD row (including quoted CSV names).
pub fn verify_wheel(path: &Path) -> Result<()> {
    let mut z = zip::ZipArchive::new(File::open(path)?)?;
    let entries = zip_entries(&mut z, true, true)?;
    let files: BTreeSet<String> = entries
        .into_iter()
        .filter(|(_, d)| !d)
        .map(|(n, _)| n)
        .collect();
    if files.contains("certifi/cacert.pem") {
        let metadata: Vec<_> = files
            .iter()
            .filter(|s| s.ends_with(".dist-info/METADATA"))
            .collect();
        ensure!(
            metadata.len() == 1,
            "CA bundle requires certifi wheel identity"
        );
        let mut meta = String::new();
        z.by_name(metadata[0])?
            .take(MAX_META + 1)
            .read_to_string(&mut meta)?;
        ensure!(
            meta.len() as u64 <= MAX_META
                && meta
                    .lines()
                    .any(|s| s.trim_end_matches('\r') == "Name: certifi"),
            "CA bundle requires certifi wheel identity"
        );
        let mut bundle = String::new();
        z.by_name("certifi/cacert.pem")?
            .take(MAX_META + 1)
            .read_to_string(&mut bundle)?;
        ensure!(
            bundle.len() as u64 <= MAX_META
                && bundle.contains("-----BEGIN CERTIFICATE-----")
                && bundle.contains("-----END CERTIFICATE-----")
                && !bundle.contains("PRIVATE KEY-----"),
            "invalid public CA bundle"
        );
    }
    let records: Vec<_> = files
        .iter()
        .filter(|s| s.ends_with(".dist-info/RECORD"))
        .collect();
    ensure!(records.len() == 1, "wheel requires one RECORD");
    let record = records[0].clone();
    let rows = {
        let f = z.by_name(&record)?;
        ensure!(f.size() <= MAX_META, "wheel RECORD too large");
        csv::ReaderBuilder::new()
            .has_headers(false)
            .flexible(false)
            .from_reader(f)
            .records()
            .collect::<std::result::Result<Vec<_>, _>>()?
    };
    let mut seen = BTreeSet::new();
    for row in rows {
        ensure!(row.len() == 3, "invalid wheel RECORD row");
        let n = &row[0];
        name(n, true, true)?;
        ensure!(seen.insert(n.to_owned()), "duplicate wheel RECORD row");
        ensure!(files.contains(n), "unexpected wheel RECORD member");
        if n == record {
            ensure!(
                row[1].is_empty() && row[2].is_empty(),
                "RECORD must not hash itself"
            );
            continue;
        }
        ensure!(
            !row[2].is_empty() && row[2].bytes().all(|b| b.is_ascii_digit()),
            "invalid wheel RECORD size"
        );
        let size: u64 = row[2].parse()?;
        let f = z.by_name(n)?;
        ensure!(f.size() == size, "wheel RECORD length mismatch");
        let (_, hash) = digest(f, size)?;
        ensure!(
            row[1] == format!("sha256={}", URL_SAFE_NO_PAD.encode(hash)),
            "wheel RECORD hash mismatch"
        );
    }
    ensure!(seen == files, "wheel RECORD member mismatch");
    Ok(())
}
pub fn verify_wheelhouse(root: &Path, expected_lock: &Path) -> Result<()> {
    ancestors(root)?;
    ensure!(
        regular(expected_lock, false)?.len() <= MAX_META,
        "lock too large"
    );
    let expected = fs::read(expected_lock)?;
    ensure!(expected.len() as u64 <= MAX_META, "lock too large");
    ensure!(
        regular(&root.join("lock.json"), false)?.len() == expected.len() as u64,
        "wheelhouse lock length differs from trusted lock"
    );
    ensure!(
        fs::read(root.join("lock.json"))? == expected,
        "wheelhouse lock differs from trusted release lock"
    );
    let lock: Lock = serde_json::from_slice(&expected)?;
    ensure!(
        lock.schema_version == 1 && !lock.wheels.is_empty(),
        "invalid dependency lock schema"
    );
    let _ = (
        &lock.target,
        &lock.python_version,
        &lock.inputs_sha256,
        &lock.resolver,
    );
    let mut package_names = BTreeSet::new();
    let mut expected_files =
        BTreeSet::from(["lock.json".to_owned(), "requirements.txt".to_owned()]);
    let mut filenames = Vec::new();
    for w in &lock.wheels {
        ensure!(
            package_token(&w.name, false) && package_token(&w.version, true),
            "invalid locked package identity"
        );
        let canonical = w
            .name
            .split(['-', '_', '.'])
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("-")
            .to_lowercase();
        ensure!(package_names.insert(canonical), "duplicate locked package");
        name(&w.filename, true, false)?;
        ensure!(
            !w.filename.contains('/') && w.filename.ends_with(".whl"),
            "invalid wheel filename"
        );
        filenames.push((w.filename.clone(), false));
        let rel = format!("wheels/{}", w.filename);
        ensure!(
            expected_files.insert(rel.clone()),
            "duplicate wheel filename"
        );
        check_member(&Member {
            path: rel.clone(),
            bytes: w.bytes,
            sha256: w.sha256.clone(),
        })?;
        let p = root.join(rel);
        ensure!(
            regular(&p, false)?.len() == w.bytes && digest(File::open(&p)?, w.bytes)?.0 == w.sha256,
            "locked wheel hash/length mismatch"
        );
        verify_wheel(&p)?;
        let _ = &w.url;
    }
    unique(&filenames, true, false)?;
    let mut actual = BTreeSet::new();
    for e in walkdir::WalkDir::new(root).follow_links(false).min_depth(1) {
        let e = e?;
        if e.file_type().is_dir() {
            regular(e.path(), true)?;
        } else {
            regular(e.path(), false)?;
            actual.insert(
                e.path()
                    .strip_prefix(root)?
                    .to_str()
                    .context("non-UTF8 wheelhouse member")?
                    .replace('\\', "/"),
            );
        }
    }
    ensure!(
        actual == expected_files,
        "wheelhouse member set differs from dependency lock"
    );
    let mut wheels: Vec<_> = lock.wheels.iter().collect();
    wheels.sort_by_key(|w| &w.name);
    let mut requirements = "--only-binary=:all:\n--require-hashes\n".to_owned();
    for w in wheels {
        requirements.push_str(&format!(
            "{}=={} --hash=sha256:{}\n",
            w.name, w.version, w.sha256
        ));
    }
    ensure!(
        regular(&root.join("requirements.txt"), false)?.len() <= MAX_META,
        "requirements too large"
    );
    ensure!(
        fs::read_to_string(root.join("requirements.txt"))?.replace("\r\n", "\n") == requirements,
        "wheelhouse requirements differ from lock"
    );
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, io::Write, path::PathBuf};
    fn temp() -> PathBuf {
        let p = std::env::temp_dir().join(format!("mls-extract-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&p).unwrap();
        // macOS exposes its temporary directory through /var -> /private/var.
        // Production resolves owned roots before extraction; fixtures must too.
        p.canonicalize().unwrap()
    }
    fn zip(path: &Path, entries: &[(&str, &[u8])]) {
        let mut z = zip::ZipWriter::new(fs::File::create(path).unwrap());
        for (name, body) in entries {
            z.start_file(*name, zip::write::SimpleFileOptions::default())
                .unwrap();
            z.write_all(body).unwrap();
        }
        z.finish().unwrap();
    }
    #[test]
    fn archive_validates_before_destination_creation() {
        let p = temp();
        let source = p.join("bad.zip");
        zip(
            &source,
            &[
                ("../escape", b"bad"),
                (
                    "ARCHIVE-MANIFEST.json",
                    br#"{"schema_version":1,"members":[]}"#,
                ),
            ],
        );
        let dst = p.join("new");
        assert!(extract_zip(&source, &dst).is_err());
        assert!(!dst.exists());
        assert!(!p.parent().unwrap().join("escape").exists());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn valid_archive_extracts_exact_hashes() {
        let p = temp();
        let source = p.join("ok.zip");
        zip(&source,&[("a/file",b"abc"),("ARCHIVE-MANIFEST.json",br#"{"schema_version":1,"members":[{"path":"a/file","bytes":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}]}"#)]);
        let dst = p.join("new");
        let members = extract_zip(&source, &dst).unwrap();
        assert_eq!(fs::read(dst.join("a/file")).unwrap(), b"abc");
        verify_inventory(&dst, &members).unwrap();
        fs::write(dst.join("a/file"), b"evil").unwrap();
        assert!(verify_inventory(&dst, &members).is_err());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn rejects_windows_escapes_case_conflicts_and_file_prefixes_before_writes() {
        for paths in [
            vec!["/absolute"],
            vec!["C:/escape"],
            vec!["\\\\host/share"],
            vec!["safe/../escape"],
            vec!["safe/CON.txt"],
            vec!["safe/a.", "other"],
            vec!["A/x", "a/y"],
            vec!["a", "a/child"],
            vec!["X", "x"],
        ] {
            let p = temp();
            let src = p.join("bad.zip");
            let mut entries: Vec<_> = paths.iter().map(|n| (*n, b"abc".as_slice())).collect();
            entries.push((MANIFEST, br#"{"schema_version":1,"members":[]}"#));
            zip(&src, &entries);
            let dst = p.join("new");
            assert!(extract_zip(&src, &dst).is_err(), "{paths:?}");
            assert!(!dst.exists());
            fs::remove_dir_all(p).unwrap();
        }
    }
    #[test]
    fn hash_failure_does_not_create_destination() {
        let p = temp();
        let src = p.join("bad.zip");
        zip(&src,&[("a",b"xyz"),(MANIFEST,br#"{"schema_version":1,"members":[{"path":"a","bytes":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}]}"#)]);
        let dst = p.join("new");
        assert!(extract_zip(&src, &dst).is_err());
        assert!(!dst.exists());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn refuses_existing_owned_destination() {
        let p = temp();
        let src = p.join("ok.zip");
        zip(&src, &[(MANIFEST, br#"{"schema_version":1,"members":[]}"#)]);
        let dst = p.join("existing");
        fs::create_dir(&dst).unwrap();
        fs::write(dst.join("keep"), b"keep").unwrap();
        assert!(extract_zip(&src, &dst).is_err());
        assert_eq!(fs::read(dst.join("keep")).unwrap(), b"keep");
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn rejects_declared_expansion_and_entry_limits() {
        assert!(budget([MAX_FILE + 1].into_iter()).is_err());
        assert!(budget([MAX_FILE; 5].into_iter()).is_err());
        assert!(unique(&vec![("a".into(), false); MAX_ENTRIES + 1], false, false).is_err());
    }
    fn tar(path: &Path, items: &[(&str, u8, &str, &[u8])]) {
        let gz = flate2::write::GzEncoder::new(
            fs::File::create(path).unwrap(),
            flate2::Compression::fast(),
        );
        let mut t = tar::Builder::new(gz);
        for (n, kind, link, body) in items {
            let mut h = tar::Header::new_gnu();
            h.set_path(n).unwrap();
            h.set_entry_type(tar::EntryType::new(*kind));
            h.set_size(body.len() as u64);
            h.set_mode(0o755);
            if !link.is_empty() {
                h.set_link_name(link).unwrap();
            }
            h.set_cksum();
            t.append(&h, *body).unwrap();
        }
        t.into_inner().unwrap().finish().unwrap();
    }
    #[test]
    fn python_regular_archive_extracts_and_corrupt_gzip_is_rejected_before_writes() {
        let p = temp();
        let src = p.join("python.tar.gz");
        tar(&src, &[("python/bin/python3.14", b'0', "", b"exe")]);
        let dst = p.join("new");
        extract_python(&src, &dst).unwrap();
        assert_eq!(fs::read(dst.join("python/bin/python3.14")).unwrap(), b"exe");
        let mut bytes = fs::read(&src).unwrap();
        let last = bytes.len() - 1;
        bytes[last] ^= 0xff;
        fs::write(&src, bytes).unwrap();
        let bad = p.join("bad");
        assert!(extract_python(&src, &bad).is_err());
        assert!(!bad.exists());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn python_rejects_escaping_links_specials_case_and_directory_links() {
        for items in [
            vec![("python/bin/a", b'2', "../../../escape", b"".as_slice())],
            vec![("python/bin/a", b'1', "outside", b"".as_slice())],
            vec![("python/pipe", b'6', "", b"".as_slice())],
            #[cfg(not(target_os = "linux"))]
            vec![
                ("python/A", b'0', "", b"a".as_slice()),
                ("python/a", b'0', "", b"a".as_slice()),
            ],
            vec![
                ("python/dir", b'5', "", b"".as_slice()),
                ("python/alias", b'2', "dir", b"".as_slice()),
            ],
        ] {
            let p = temp();
            let src = p.join("bad.tar.gz");
            tar(&src, &items);
            let dst = p.join("new");
            assert!(extract_python(&src, &dst).is_err());
            assert!(!dst.exists());
            fs::remove_dir_all(p).unwrap();
        }
    }
    #[test]
    fn internal_link_graph_requires_regular_contained_acyclic_target() {
        assert!(link_target("python/bin/a", "../../../escape", true).is_err());
        assert!(link_target("python/bin/a", "/absolute", true).is_err());
        let mut m = BTreeMap::new();
        for (n, k, l) in [
            ("python/a", 2, Some("python/b")),
            ("python/b", 3, Some("python/a")),
        ] {
            m.insert(
                n.to_owned(),
                TarMember {
                    name: n.into(),
                    size: 0,
                    kind: k,
                    link: l.map(str::to_owned),
                    mode: 0o755,
                },
            );
        }
        assert!(resolve_file("python/a", &m).is_err());
        m.get_mut("python/b").unwrap().kind = 0;
        assert_eq!(resolve_file("python/a", &m).unwrap(), "python/b");
    }
    #[cfg(unix)]
    #[test]
    fn python_internal_file_links_are_materialized_without_symlinks() {
        let p = temp();
        let src = p.join("ok.tar.gz");
        tar(
            &src,
            &[
                ("python/bin/python3.14", b'0', "", b"exe"),
                ("python/bin/python3", b'2', "python3.14", b""),
                ("python/bin/python", b'1', "python/bin/python3", b""),
            ],
        );
        let dst = p.join("new");
        extract_python(&src, &dst).unwrap();
        for n in ["python3.14", "python3", "python"] {
            let p = dst.join("python/bin").join(n);
            assert!(!fs::symlink_metadata(&p).unwrap().file_type().is_symlink());
            assert_eq!(fs::read(p).unwrap(), b"exe");
        }
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn wheel_record_parses_quoted_csv_and_directory_entries() {
        let p = temp();
        let src = p.join("wheel.whl");
        let h = URL_SAFE_NO_PAD.encode(Sha256::digest(b"abc"));
        let record = format!("\"pkg/a,b.py\",sha256={h},3\npkg-1.dist-info/RECORD,,\n");
        let mut z = zip::ZipWriter::new(fs::File::create(&src).unwrap());
        z.add_directory("pkg/", zip::write::SimpleFileOptions::default())
            .unwrap();
        for (n, b) in [
            ("pkg/a,b.py", b"abc".as_slice()),
            ("pkg-1.dist-info/RECORD", record.as_bytes()),
        ] {
            z.start_file(n, zip::write::SimpleFileOptions::default())
                .unwrap();
            z.write_all(b).unwrap();
        }
        z.finish().unwrap();
        verify_wheel(&src).unwrap();
        zip(
            &src,
            &[
                ("pkg/a,b.py", b"bad"),
                ("pkg-1.dist-info/RECORD", record.as_bytes()),
            ],
        );
        assert!(verify_wheel(&src).is_err());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn wheel_record_requires_complete_file_set_and_certifi_identity() {
        let p = temp();
        let src = p.join("bad.whl");
        zip(
            &src,
            &[
                (
                    "certifi/cacert.pem",
                    b"-----BEGIN CERTIFICATE-----\na\n-----END CERTIFICATE-----",
                ),
                ("fake-1.dist-info/METADATA", b"Name: fake\n"),
                ("fake-1.dist-info/RECORD", b"fake-1.dist-info/RECORD,,\n"),
            ],
        );
        assert!(verify_wheel(&src).is_err());
        zip(
            &src,
            &[
                ("pkg/a.py", b"abc"),
                ("pkg-1.dist-info/RECORD", b"pkg-1.dist-info/RECORD,,\n"),
            ],
        );
        assert!(verify_wheel(&src).is_err());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    #[ignore = "requires local Commit 03 candidate artifacts; verifies actual extraction and wheelhouse"]
    fn real_windows_candidate_archives() {
        let candidate = std::env::var_os("MLS_ARCHIVE_CANDIDATE_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                Path::new(env!("CARGO_MANIFEST_DIR")).join("target/distribution/local-candidate-v2")
            });
        let p = temp();
        let app = p.join("app");
        let members = extract_zip(
            &candidate.join("mlstudio-0.6.0-windows-x64-application.zip"),
            &app,
        )
        .unwrap();
        verify_inventory(&app, &members).unwrap();
        let wheels = p.join("wheelhouse");
        extract_zip(
            &candidate.join("mlstudio-0.6.0-windows-x64-wheelhouse.zip"),
            &wheels,
        )
        .unwrap();
        verify_wheelhouse(&wheels, &candidate.join("windows-x64.json")).unwrap();
        extract_python(
            &candidate.join("cpython-3.14.2+20251217-x86_64-pc-windows-msvc-install_only.tar.gz"),
            &p.join("runtime"),
        )
        .unwrap();
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn case_sensitive_interpreter_policy_preserves_linux_terminfo_aliases() {
        let entries = vec![
            ("python/share/terminfo/2/2621A".into(), false),
            ("python/share/terminfo/2/2621a".into(), false),
        ];
        unique_case(&entries, false, false, false).unwrap();
        assert!(unique_case(&entries, false, false, true).is_err());
    }
    #[test]
    fn zip_symlink_and_tar_metadata_are_rejected_before_writes() {
        let p = temp();
        let src = p.join("links.zip");
        let mut z = zip::ZipWriter::new(fs::File::create(&src).unwrap());
        z.add_symlink("a", "../escape", zip::write::SimpleFileOptions::default())
            .unwrap();
        z.finish().unwrap();
        let dst = p.join("zip");
        assert!(extract_zip(&src, &dst).is_err());
        assert!(!dst.exists());
        let src = p.join("metadata.tar.gz");
        tar(&src, &[("python/pax", b'x', "", b"999999 path=outside")]);
        let dst = p.join("tar");
        assert!(extract_python(&src, &dst).is_err());
        assert!(!dst.exists());
        let mut bounded = Bounded {
            inner: b"too long".as_slice(),
            remaining: 3,
        };
        assert!(io::copy(&mut bounded, &mut io::sink()).is_err());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn wheelhouse_binds_lock_requirements_hashes_and_exact_wheels() {
        let p = temp();
        let root = p.join("wheelhouse");
        fs::create_dir_all(root.join("wheels")).unwrap();
        let wheel = root.join("wheels/pkg-1-py3-none-any.whl");
        let body = b"abc";
        let h = URL_SAFE_NO_PAD.encode(Sha256::digest(body));
        let record = format!("pkg/a.py,sha256={h},3\npkg-1.dist-info/RECORD,,\n");
        zip(
            &wheel,
            &[
                ("pkg/a.py", body),
                ("pkg-1.dist-info/RECORD", record.as_bytes()),
            ],
        );
        let wheel_bytes = fs::read(&wheel).unwrap();
        let sha = format!("{:x}", Sha256::digest(&wheel_bytes));
        let lock=serde_json::to_vec(&serde_json::json!({"schema_version":1,"target":"windows-x64","python_version":"3.14.2","inputs_sha256":"0".repeat(64),"resolver":{"name":"uv","version":"test","exclude_newer":"2026-11-26"},"wheels":[{"name":"pkg","version":"1","filename":"pkg-1-py3-none-any.whl","bytes":wheel_bytes.len(),"sha256":sha,"url":"https://example.test/pkg.whl"}]})).unwrap();
        let expected = p.join("expected-lock.json");
        fs::write(&expected, &lock).unwrap();
        fs::write(root.join("lock.json"), &lock).unwrap();
        let requirements =
            format!("--only-binary=:all:\n--require-hashes\npkg==1 --hash=sha256:{sha}\n");
        fs::write(root.join("requirements.txt"), &requirements).unwrap();
        verify_wheelhouse(&root, &expected).unwrap();
        fs::write(root.join("wheels/extra.whl"), b"extra").unwrap();
        assert!(verify_wheelhouse(&root, &expected).is_err());
        fs::remove_file(root.join("wheels/extra.whl")).unwrap();
        fs::write(root.join("requirements.txt"), "pkg==2\n").unwrap();
        assert!(verify_wheelhouse(&root, &expected).is_err());
        fs::write(root.join("requirements.txt"), requirements).unwrap();
        fs::write(root.join("lock.json"), b"{}").unwrap();
        assert!(verify_wheelhouse(&root, &expected).is_err());
        fs::write(root.join("lock.json"), lock).unwrap();
        fs::write(&wheel, b"tampered").unwrap();
        assert!(verify_wheelhouse(&root, &expected).is_err());
        fs::remove_dir_all(p).unwrap();
    }
    #[cfg(unix)]
    #[test]
    fn refuses_symlinked_extraction_parent_and_inventory_entries() {
        use std::os::unix::fs::symlink;
        let p = temp();
        let actual = p.join("actual");
        fs::create_dir(&actual).unwrap();
        let link = p.join("link");
        symlink(&actual, &link).unwrap();
        let src = p.join("ok.zip");
        zip(&src, &[(MANIFEST, br#"{"schema_version":1,"members":[]}"#)]);
        assert!(extract_zip(&src, &link.join("new")).is_err());
        assert!(!actual.join("new").exists());
        let root = p.join("root");
        fs::create_dir(&root).unwrap();
        fs::write(p.join("external"), b"abc").unwrap();
        symlink(p.join("external"), root.join("a")).unwrap();
        let members = vec![Member {
            path: "a".into(),
            bytes: 3,
            sha256: format!("{:x}", Sha256::digest(b"abc")),
        }];
        assert!(verify_inventory(&root, &members).is_err());
        fs::remove_dir_all(p).unwrap();
    }
}
