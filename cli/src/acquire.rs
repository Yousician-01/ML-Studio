//! Verified, bounded acquisition. Locations come from the trusted release descriptor,
//! never from URL fields in a downloaded manifest. HTTPS_PROXY/NO_PROXY and native
//! certificate roots are handled by reqwest; an explicit PEM bundle only adds roots.
use anyhow::{Context, Result, bail, ensure};
use reqwest::{Url, blocking::Client, header};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{self, IsTerminal, Read, Write},
    path::{Path, PathBuf},
    sync::{atomic::Ordering, mpsc},
    thread,
    time::{Duration, Instant},
};

pub const MAX_ARTIFACT_BYTES: u64 = 1024 * 1024 * 1024;
const TRANSFER_TIMEOUT: Duration = Duration::from_secs(300);

pub struct Expected {
    pub filename: String,
    pub sha256: String,
    pub bytes: u64,
}

#[derive(Clone)]
pub struct Cache {
    root: PathBuf,
    offline: bool,
    allowed_hosts: Vec<String>,
    client: Client,
    transfer_timeout: Duration,
    #[cfg(test)]
    allow_test_http: bool,
}

impl Cache {
    pub fn new(
        root: PathBuf,
        offline: bool,
        allowed_hosts: Vec<String>,
        ca: Option<PathBuf>,
    ) -> Result<Self> {
        for host in &allowed_hosts {
            ensure!(
                !host.is_empty()
                    && host == &host.to_ascii_lowercase()
                    && host
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-'),
                "Trusted download hosts must be exact lowercase DNS names"
            );
        }
        let mut builder = Client::builder()
            .https_only(true)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .referer(false)
            .connect_timeout(Duration::from_secs(10))
            .timeout(TRANSFER_TIMEOUT)
            .user_agent(concat!("mls/", env!("CARGO_PKG_VERSION")));
        if let Some(path) = ca {
            let metadata =
                fs::metadata(&path).context("Cannot read extra CA certificate bundle")?;
            ensure!(
                metadata.is_file() && metadata.len() <= 1024 * 1024,
                "Extra CA bundle must be a PEM file at most 1 MiB"
            );
            let mut pem = Vec::new();
            File::open(path)
                .context("Cannot open extra CA certificate bundle")?
                .take(1024 * 1024 + 1)
                .read_to_end(&mut pem)
                .context("Cannot read extra CA certificate bundle")?;
            ensure!(pem.len() <= 1024 * 1024, "Extra CA bundle exceeds 1 MiB");
            let certificates = reqwest::Certificate::from_pem_bundle(&pem)
                .map_err(|_| anyhow::anyhow!("Invalid extra CA PEM certificate bundle"))?;
            ensure!(
                !certificates.is_empty(),
                "Extra CA PEM bundle contains no certificates"
            );
            for certificate in certificates {
                builder = builder.add_root_certificate(certificate);
            }
        }
        let client = builder.build().map_err(|_| {
            anyhow::anyhow!(
                "Cannot initialize verified HTTPS client; check proxy and certificate configuration"
            )
        })?;
        let root = crate::config::absolute(&root)?;
        if let Ok(metadata) = fs::symlink_metadata(&root) {
            ensure!(
                !is_link(&metadata),
                "Artifact cache root must not be a link or reparse point"
            );
        }
        // Resolve platform aliases in existing ancestors (e.g. macOS /var) once;
        // all content-key directories within the selected cache still reject links.
        let root = crate::config::resolved_location(&root)?;
        safe_directory(&root)?;
        Ok(Self {
            root,
            offline,
            allowed_hosts,
            client,
            transfer_timeout: TRANSFER_TIMEOUT,
            #[cfg(test)]
            allow_test_http: false,
        })
    }

    /// Inspect under the same OS lock as acquisition, verifying every cached byte.
    /// A corrupt regular cache file is preserved beside it with a unique suffix.
    pub fn verify_cached(&self, expected: &Expected) -> Result<Option<PathBuf>> {
        let (path, _lock) = self.locked_path(expected)?;
        self.inspect_locked(&path, expected)
    }

    pub fn obtain(&self, location: &str, expected: &Expected) -> Result<PathBuf> {
        let (path, _lock) = self.locked_path(expected)?;
        if let Some(hit) = self.inspect_locked(&path, expected)? {
            eprintln!(
                "Cache hit: {} ({} verified bytes)",
                expected.filename, expected.bytes
            );
            return Ok(hit);
        }
        let remote = location.contains("://");
        ensure!(
            !self.offline || !remote,
            "Artifact {} is missing or corrupt in offline cache ({} bytes, SHA-256 {}); supply the local artifact or prepare online",
            expected.filename,
            expected.bytes,
            expected.sha256
        );
        let deadline = Instant::now() + self.transfer_timeout;
        let mut last_error = None;
        for attempt in 0..3 {
            check_running(deadline)?;
            let part = path.with_file_name(format!(
                "{}.{}.part",
                expected.filename,
                uuid::Uuid::new_v4()
            ));
            let mut temporary = Partial::new(part)?;
            let mut progress = Progress::new(expected);
            let outcome = if remote {
                self.remote(
                    location,
                    expected,
                    temporary.file.as_mut().unwrap(),
                    &mut progress,
                    deadline,
                )
            } else {
                self.local(
                    Path::new(location),
                    expected,
                    temporary.file.as_mut().unwrap(),
                    &mut progress,
                    deadline,
                )
            };
            match outcome {
                Ok(()) => {
                    temporary
                        .file
                        .as_ref()
                        .unwrap()
                        .sync_all()
                        .context("Cannot flush verified artifact; check available disk space")?;
                    // No cache reader/publisher can race us: the OS artifact lock is held.
                    ensure!(
                        !path.try_exists()?,
                        "Verified cache destination unexpectedly appeared"
                    );
                    drop(temporary.file.take());
                    fs::rename(&temporary.path, &path).context("Cannot publish verified artifact; check available disk space and permissions")?;
                    progress.finish();
                    return Ok(path);
                }
                Err(Failure::Permanent(error)) => return Err(error),
                Err(Failure::Transient(reason)) => {
                    last_error = Some(reason);
                    if attempt < 2 {
                        eprintln!(
                            "Retrying {} after transient transfer failure ({}/3)",
                            expected.filename,
                            attempt + 2
                        );
                        for _ in 0..(attempt + 1) * 2 {
                            check_running(deadline)?;
                            thread::sleep(Duration::from_millis(100));
                        }
                    }
                }
            }
        }
        bail!(
            "Cannot acquire {} after 3 attempts: {}; check connection, HTTPS_PROXY/NO_PROXY and --ca-cert, then retry",
            expected.filename,
            last_error.unwrap_or("transfer failed")
        )
    }

    fn locked_path(&self, expected: &Expected) -> Result<(PathBuf, File)> {
        validate_expected(expected)?;
        safe_directory(&self.root)?;
        let directory = self.root.join(&expected.sha256);
        safe_directory(&directory)?;
        let path = directory.join(&expected.filename);
        let lock_path = directory.join(".acquire.lock");
        reject_link_or_nonfile(&lock_path)?;
        let file = File::options()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(&lock_path)
            .context("Cannot open artifact cache lock")?;
        let deadline = Instant::now() + self.transfer_timeout;
        loop {
            check_running(deadline)?;
            match file.try_lock() {
                Ok(()) => return Ok((path, file)),
                Err(std::fs::TryLockError::WouldBlock) => thread::sleep(Duration::from_millis(100)),
                Err(error) => return Err(error).context("Cannot acquire OS artifact cache lock"),
            }
        }
    }

    fn inspect_locked(&self, path: &Path, expected: &Expected) -> Result<Option<PathBuf>> {
        if !reject_link_or_nonfile(path)? {
            return Ok(None);
        }
        let mut file = File::open(path).context("Cannot inspect cached artifact")?;
        let mut verifier = Verifier::new(expected);
        let mut buffer = [0; 65536];
        let deadline = Instant::now() + self.transfer_timeout;
        let valid = if file.metadata()?.len() != expected.bytes {
            false
        } else {
            loop {
                check_running(deadline)?;
                let count = file
                    .read(&mut buffer)
                    .context("Cannot read cached artifact")?;
                if count == 0 {
                    break;
                }
                if verifier.accept(&buffer[..count]).is_err() {
                    break;
                }
            }
            verifier.finish().is_ok()
        };
        drop(file);
        if valid {
            return Ok(Some(path.to_path_buf()));
        }
        let quarantine = path.with_file_name(format!(
            "{}.corrupt-{}",
            expected.filename,
            uuid::Uuid::new_v4()
        ));
        fs::rename(path, quarantine)
            .context("Cannot quarantine corrupted cache file; check permissions")?;
        eprintln!(
            "Quarantined corrupted cached artifact: {}",
            expected.filename
        );
        Ok(None)
    }

    fn local(
        &self,
        source: &Path,
        expected: &Expected,
        destination: &mut File,
        progress: &mut Progress,
        deadline: Instant,
    ) -> std::result::Result<(), Failure> {
        let mut file = File::open(source)
            .context("Cannot open local artifact; supply the exact required file")?;
        ensure_failure(
            file.metadata()?.is_file(),
            "Local artifact must be a regular file",
        )?;
        ensure_failure(
            file.metadata()?.len() == expected.bytes,
            "Local artifact byte length does not match trusted descriptor",
        )?;
        let mut verifier = Verifier::new(expected);
        let mut buffer = [0; 65536];
        loop {
            check_running(deadline)?;
            let count = file
                .read(&mut buffer)
                .context("Cannot read local artifact")?;
            if count == 0 {
                break;
            }
            verifier.accept(&buffer[..count])?;
            destination.write_all(&buffer[..count]).context(
                "Cannot write artifact cache; check available disk space and permissions",
            )?;
            progress.update(verifier.count);
        }
        verifier.finish()?;
        Ok(())
    }

    fn remote(
        &self,
        location: &str,
        expected: &Expected,
        destination: &mut File,
        progress: &mut Progress,
        deadline: Instant,
    ) -> std::result::Result<(), Failure> {
        let url =
            Url::parse(location).map_err(|_| anyhow::anyhow!("Invalid trusted artifact URL"))?;
        self.validate_url(&url)?;
        let cache = self.clone();
        let expected_bytes = expected.bytes;
        let (sender, receiver) = mpsc::sync_channel(1);
        // Only this caller writes/cache-publishes. A blocked HTTP reader owns no
        // filesystem handles; dropping the receiver cancels its next send. This
        // keeps STOP responsive even while TLS/header/body reads are blocked.
        thread::spawn(move || {
            let result = cache
                .response(url, expected_bytes, deadline)
                .and_then(|mut response| {
                    let mut buffer = [0; 65536];
                    loop {
                        if Instant::now() >= deadline {
                            return Err(Failure::Transient("transfer timed out"));
                        }
                        let count = response.read(&mut buffer).map_err(|_| {
                            Failure::Transient("response was interrupted or timed out")
                        })?;
                        if count == 0 {
                            return Ok(());
                        }
                        if sender.send(Ok(buffer[..count].to_vec())).is_err() {
                            return Ok(());
                        }
                    }
                });
            let _ = sender.send(result.map(|()| Vec::new()));
        });
        let mut verifier = Verifier::new(expected);
        loop {
            check_running(deadline)?;
            match receiver.recv_timeout(Duration::from_millis(100)) {
                Ok(Ok(bytes)) if bytes.is_empty() => break,
                Ok(Ok(bytes)) => {
                    verifier.accept(&bytes)?;
                    destination.write_all(&bytes).context(
                        "Cannot write artifact cache; check available disk space and permissions",
                    )?;
                    progress.update(verifier.count);
                }
                Ok(Err(failure)) => return Err(failure),
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    return Err(Failure::Transient("transfer worker interrupted"));
                }
            }
        }
        if verifier.count != expected.bytes {
            return Err(Failure::Transient("response was truncated"));
        }
        verifier.finish()?;
        Ok(())
    }

    fn response(
        &self,
        mut url: Url,
        bytes: u64,
        deadline: Instant,
    ) -> std::result::Result<reqwest::blocking::Response, Failure> {
        for redirects in 0..=3 {
            self.validate_url(&url)?;
            check_running(deadline)?;
            let response = self
                .client
                .get(url.clone())
                .header(header::ACCEPT_ENCODING, "identity")
                .timeout(deadline.saturating_duration_since(Instant::now()))
                .send()
                .map_err(classify_request_error)?;
            let status = response.status();
            if matches!(status.as_u16(), 301 | 302 | 303 | 307 | 308) {
                ensure_failure(redirects < 3, "Artifact redirect limit exceeded")?;
                let target = response
                    .headers()
                    .get(header::LOCATION)
                    .and_then(|value| value.to_str().ok())
                    .context("Artifact redirect has no valid Location")?;
                url = url
                    .join(target)
                    .map_err(|_| anyhow::anyhow!("Invalid artifact redirect Location"))?;
                continue;
            }
            if matches!(status.as_u16(), 408 | 429 | 500 | 502 | 503 | 504) {
                return Err(Failure::Transient("HTTP server temporarily unavailable"));
            }
            ensure_failure(
                status == reqwest::StatusCode::OK,
                &format!(
                    "Artifact server returned HTTP {}; check the trusted release location",
                    status.as_u16()
                ),
            )?;
            if let Some(length) = response.headers().get(header::CONTENT_LENGTH) {
                let length = length
                    .to_str()
                    .ok()
                    .and_then(|value| value.parse::<u64>().ok())
                    .context("Invalid artifact Content-Length")?;
                ensure_failure(
                    length == bytes,
                    "Artifact Content-Length does not match trusted byte length",
                )?;
            }
            ensure_failure(
                response
                    .headers()
                    .get(header::CONTENT_ENCODING)
                    .is_none_or(|value| value == "identity"),
                "Encoded artifact response rejected; expected exact archive bytes",
            )?;
            return Ok(response);
        }
        unreachable!()
    }

    fn validate_url(&self, url: &Url) -> Result<()> {
        let secure = url.scheme() == "https";
        #[cfg(test)]
        let secure = secure
            || (self.allow_test_http
                && url.scheme() == "http"
                && url.host_str() == Some("127.0.0.1"));
        ensure!(secure, "Artifact downloads require HTTPS");
        ensure!(
            url.username().is_empty() && url.password().is_none() && url.fragment().is_none(),
            "Artifact URL credentials and fragments are forbidden"
        );
        ensure!(
            url.host_str()
                .is_some_and(|host| self.allowed_hosts.iter().any(|allowed| host == allowed)),
            "Artifact download host is not explicitly trusted"
        );
        Ok(())
    }

    #[cfg(test)]
    fn test_http(root: PathBuf) -> Self {
        let mut cache = Self::new(root, false, vec!["127.0.0.1".into()], None).unwrap();
        cache.allow_test_http = true;
        cache.client = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .timeout(Duration::from_secs(3))
            .build()
            .unwrap();
        cache
    }
}

enum Failure {
    Transient(&'static str),
    Permanent(anyhow::Error),
}
impl From<anyhow::Error> for Failure {
    fn from(error: anyhow::Error) -> Self {
        Self::Permanent(error)
    }
}
impl From<io::Error> for Failure {
    fn from(error: io::Error) -> Self {
        Self::Permanent(error.into())
    }
}
fn ensure_failure(condition: bool, message: &str) -> std::result::Result<(), Failure> {
    if condition {
        Ok(())
    } else {
        Err(Failure::Permanent(anyhow::anyhow!("{message}")))
    }
}

fn classify_request_error(error: reqwest::Error) -> Failure {
    let mut source: Option<&(dyn std::error::Error + 'static)> = Some(&error);
    let mut transient = error.is_timeout();
    while let Some(value) = source {
        if let Some(io) = value.downcast_ref::<io::Error>() {
            transient |= matches!(
                io.kind(),
                io::ErrorKind::TimedOut
                    | io::ErrorKind::ConnectionRefused
                    | io::ErrorKind::ConnectionReset
                    | io::ErrorKind::ConnectionAborted
                    | io::ErrorKind::UnexpectedEof
                    | io::ErrorKind::BrokenPipe
            );
        }
        source = value.source();
    }
    if transient {
        Failure::Transient("connection interrupted or timed out")
    } else {
        Failure::Permanent(anyhow::anyhow!(
            "HTTPS request failed; check trusted host, TLS certificates, HTTPS_PROXY/NO_PROXY and --ca-cert"
        ))
    }
}

fn validate_expected(expected: &Expected) -> Result<()> {
    ensure!(
        expected.sha256.len() == 64
            && expected
                .sha256
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "Expected SHA-256 must be 64 lowercase hexadecimal digits"
    );
    let name = &expected.filename;
    ensure!(
        !name.is_empty()
            && name.len() <= 200
            && name.as_bytes()[0].is_ascii_alphanumeric()
            && !name.ends_with('.')
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_' | b'+')),
        "Artifact filename must be a safe single component"
    );
    let stem = name.split('.').next().unwrap_or("").to_ascii_uppercase();
    ensure!(
        !matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
            && !(stem.len() == 4
                && (stem.starts_with("COM") || stem.starts_with("LPT"))
                && stem.as_bytes()[3].is_ascii_digit()),
        "Reserved artifact filename rejected"
    );
    ensure!(
        expected.bytes > 0 && expected.bytes <= MAX_ARTIFACT_BYTES,
        "Artifact size must be between 1 byte and 1 GiB"
    );
    Ok(())
}

fn check_running(deadline: Instant) -> Result<()> {
    ensure!(
        !crate::STOP.load(Ordering::SeqCst),
        "Artifact acquisition interrupted; retry to reuse verified cache entries"
    );
    ensure!(
        Instant::now() < deadline,
        "Artifact acquisition timed out; check connection and retry"
    );
    Ok(())
}

fn safe_directory(path: &Path) -> Result<()> {
    if let Some(parent) = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
    {
        safe_directory(parent)?;
    }
    match fs::symlink_metadata(path) {
        Ok(metadata) => ensure!(
            metadata.is_dir() && !is_link(&metadata),
            "Artifact cache directory must not be a link or reparse point"
        ),
        Err(error) if error.kind() == io::ErrorKind::NotFound => match fs::create_dir(path) {
            Ok(()) => (),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                let metadata = fs::symlink_metadata(path)
                    .context("Cannot inspect concurrent artifact cache directory")?;
                ensure!(
                    metadata.is_dir() && !is_link(&metadata),
                    "Artifact cache directory must not be a link or reparse point"
                );
            }
            Err(error) => return Err(error).context("Cannot create artifact cache directory"),
        },
        Err(error) => return Err(error).context("Cannot inspect artifact cache directory"),
    }
    Ok(())
}
fn is_link(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        metadata.file_type().is_symlink() || metadata.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        metadata.file_type().is_symlink()
    }
}
fn reject_link_or_nonfile(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            ensure!(
                metadata.is_file() && !is_link(&metadata),
                "Artifact cache entry must be a regular file, never a link"
            );
            Ok(true)
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error).context("Cannot inspect artifact cache entry"),
    }
}

struct Verifier<'a> {
    expected: &'a Expected,
    count: u64,
    hash: Sha256,
}
impl<'a> Verifier<'a> {
    fn new(expected: &'a Expected) -> Self {
        Self {
            expected,
            count: 0,
            hash: Sha256::new(),
        }
    }
    fn accept(&mut self, bytes: &[u8]) -> Result<()> {
        self.count = self
            .count
            .checked_add(bytes.len() as u64)
            .context("Artifact byte counter overflow")?;
        ensure!(
            self.count <= self.expected.bytes && self.count <= MAX_ARTIFACT_BYTES,
            "Artifact exceeds trusted byte length; partial bytes rejected"
        );
        self.hash.update(bytes);
        Ok(())
    }
    fn finish(self) -> Result<()> {
        ensure!(
            self.count == self.expected.bytes,
            "Artifact byte length differs from trusted descriptor"
        );
        ensure!(
            format!("{:x}", self.hash.finalize()) == self.expected.sha256,
            "Artifact SHA-256 differs from trusted descriptor; bytes rejected"
        );
        Ok(())
    }
}

struct Partial {
    path: PathBuf,
    file: Option<File>,
}
impl Partial {
    fn new(path: PathBuf) -> Result<Self> {
        let file = File::options()
            .create_new(true)
            .write(true)
            .open(&path)
            .context(
                "Cannot create partial artifact; check available disk space and permissions",
            )?;
        Ok(Self {
            path,
            file: Some(file),
        })
    }
}
impl Drop for Partial {
    fn drop(&mut self) {
        drop(self.file.take());
        let _ = fs::remove_file(&self.path);
    }
}

struct Progress {
    filename: String,
    expected: u64,
    last: Instant,
    terminal: bool,
}
impl Progress {
    fn new(expected: &Expected) -> Self {
        eprintln!("Acquiring {} ({} bytes)", expected.filename, expected.bytes);
        Self {
            filename: expected.filename.clone(),
            expected: expected.bytes,
            last: Instant::now(),
            terminal: io::stderr().is_terminal(),
        }
    }
    fn update(&mut self, bytes: u64) {
        if self.last.elapsed() >= Duration::from_secs(if self.terminal { 1 } else { 15 }) {
            eprintln!(
                "Acquiring {}: {bytes}/{} bytes",
                self.filename, self.expected
            );
            self.last = Instant::now();
        }
    }
    fn finish(&self) {
        eprintln!("Verified {} ({} bytes)", self.filename, self.expected);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{net::TcpListener, thread};

    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!("mls-acquire-{}", uuid::Uuid::new_v4()));
            fs::create_dir_all(&path).unwrap();
            Self(path)
        }
        fn cache(&self, offline: bool) -> Cache {
            Cache::new(self.0.join("cache"), offline, vec![], None).unwrap()
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn expected(body: &[u8]) -> Expected {
        Expected {
            filename: "fixture.bin".into(),
            sha256: format!("{:x}", Sha256::digest(body)),
            bytes: body.len() as u64,
        }
    }
    fn server(responses: Vec<String>) -> (String, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let task = thread::spawn(move || {
            for response in responses {
                let (mut stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(3)))
                    .unwrap();
                let mut buffer = [0; 2048];
                let _ = stream.read(&mut buffer);
                let _ = stream.write_all(response.as_bytes());
            }
        });
        (format!("http://{address}/artifact"), task)
    }
    fn ok(body: &str) -> String {
        format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
    }
    #[test]
    fn local_integrity_cache_hit_offline_and_corruption_recovery() {
        let fixture = Fixture::new();
        let source = fixture.0.join("source");
        fs::write(&source, b"verified").unwrap();
        let expected = expected(b"verified");
        let cache = fixture.cache(false);
        let path = cache.obtain(source.to_str().unwrap(), &expected).unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"verified");
        assert_eq!(
            fixture
                .cache(true)
                .obtain("https://unlisted.invalid/", &expected)
                .unwrap(),
            path
        );
        fs::write(&path, b"corrupt!").unwrap();
        assert!(
            fixture
                .cache(true)
                .obtain("https://unlisted.invalid/", &expected)
                .unwrap_err()
                .to_string()
                .contains("offline")
        );
        assert!(!path.exists());
        assert_eq!(
            cache.obtain(source.to_str().unwrap(), &expected).unwrap(),
            path
        );
        assert!(
            fs::read_dir(path.parent().unwrap()).unwrap().any(|v| v
                .unwrap()
                .file_name()
                .to_string_lossy()
                .contains("corrupt"))
        );
    }
    #[test]
    fn local_size_hash_and_names_fail_without_publication() {
        let fixture = Fixture::new();
        let source = fixture.0.join("source");
        fs::write(&source, b"good").unwrap();
        let cache = fixture.cache(false);
        for invalid in [
            Expected {
                bytes: 5,
                ..expected(b"good")
            },
            expected(b"evil"),
            Expected {
                filename: "../escape".into(),
                ..expected(b"good")
            },
            Expected {
                bytes: MAX_ARTIFACT_BYTES + 1,
                ..expected(b"good")
            },
        ] {
            assert!(cache.obtain(source.to_str().unwrap(), &invalid).is_err());
        }
        assert!(!fixture.0.join("escape").exists());
        assert!(
            !cache
                .root
                .join(expected(b"good").sha256)
                .join("fixture.bin")
                .exists()
        );
    }

    #[test]
    fn pinned_python_archive_plus_filename_is_supported() {
        let fixture = Fixture::new();
        let source = fixture.0.join("source");
        fs::write(&source, b"python").unwrap();
        let mut expected = expected(b"python");
        expected.filename = "cpython-3.14.2+20251217-windows-install_only.tar.gz".into();
        let cached = fixture
            .cache(false)
            .obtain(source.to_str().unwrap(), &expected)
            .unwrap();
        assert_eq!(fs::read(cached).unwrap(), b"python");
    }
    #[test]
    fn controlled_http_success_and_transient_retry() {
        let fixture = Fixture::new();
        let (url, server) = server(vec![
            "HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".into(),
            ok("good"),
        ]);
        let cache = Cache::test_http(fixture.0.join("cache"));
        assert_eq!(
            fs::read(cache.obtain(&url, &expected(b"good")).unwrap()).unwrap(),
            b"good"
        );
        server.join().unwrap();
    }
    #[test]
    fn interrupted_response_is_retried_and_partial_is_not_published() {
        let fixture = Fixture::new();
        let broken =
            "HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nx".to_owned();
        let (url, server) = server(vec![broken.clone(), broken.clone(), broken]);
        let cache = Cache::test_http(fixture.0.join("cache"));
        assert!(cache.obtain(&url, &expected(b"good")).is_err());
        server.join().unwrap();
        assert!(cache.verify_cached(&expected(b"good")).unwrap().is_none());
        assert!(
            fs::read_dir(cache.root.join(expected(b"good").sha256))
                .unwrap()
                .all(|v| !v.unwrap().file_name().to_string_lossy().ends_with(".part"))
        );
    }
    #[test]
    fn redirects_and_production_http_are_rejected() {
        let fixture = Fixture::new();
        assert!(
            fixture
                .cache(false)
                .obtain("http://127.0.0.1:1/", &expected(b"good"))
                .is_err()
        );
        for target in [
            "http://unlisted.invalid/a",
            "http://user:secret@127.0.0.1/a",
            "file:///tmp/a",
            "http://127.0.0.1/a#fragment",
        ] {
            let (url, server) = server(vec![format!(
                "HTTP/1.1 302 Found\r\nLocation: {target}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )]);
            let error = Cache::test_http(fixture.0.join(uuid::Uuid::new_v4().to_string()))
                .obtain(&url, &expected(b"good"))
                .unwrap_err();
            assert!(!format!("{error:#}").contains("secret"));
            server.join().unwrap();
        }
    }
    #[test]
    fn same_host_redirect_is_followed_but_redirect_loops_are_bounded() {
        let fixture = Fixture::new();
        let redirect = "HTTP/1.1 302 Found\r\nLocation: /next\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_owned();
        let (url, task) = server(vec![redirect.clone(), ok("good")]);
        let cache = Cache::test_http(fixture.0.join("cache"));
        assert!(cache.obtain(&url, &expected(b"good")).is_ok());
        task.join().unwrap();
        let (url, task) = server(vec![redirect; 4]);
        let cache = Cache::test_http(fixture.0.join("second-cache"));
        assert!(
            cache
                .obtain(&url, &expected(b"good"))
                .unwrap_err()
                .to_string()
                .contains("redirect limit")
        );
        task.join().unwrap();
    }
    #[test]
    fn http_integrity_and_nontransient_status_fail_without_retry() {
        let fixture = Fixture::new();
        for response in [ok("evil"), ok("oversize"),
            "HTTP/1.1 404 Missing\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".into(),
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n8\r\noversize\r\n0\r\n\r\n".into()] {
            let (url, task) = server(vec![response]);
            let cache = Cache::test_http(fixture.0.join(uuid::Uuid::new_v4().to_string()));
            assert!(cache.obtain(&url, &expected(b"good")).is_err());
            task.join().unwrap();
            assert!(cache.verify_cached(&expected(b"good")).unwrap().is_none());
        }
    }
    #[test]
    fn timeout_interrupts_blocked_http_without_publishing() {
        let fixture = Fixture::new();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let task = thread::spawn(move || {
            let (_stream, _) = listener.accept().unwrap();
            thread::sleep(Duration::from_millis(500));
        });
        let mut cache = Cache::test_http(fixture.0.join("cache"));
        cache.transfer_timeout = Duration::from_millis(100);
        let start = Instant::now();
        assert!(
            cache
                .obtain(&format!("http://{address}/"), &expected(b"good"))
                .is_err()
        );
        assert!(start.elapsed() < Duration::from_secs(2));
        task.join().unwrap();
        assert!(cache.verify_cached(&expected(b"good")).unwrap().is_none());
    }
    #[test]
    fn stop_interrupts_waiting_http_without_publishing() {
        // Isolate the process-global STOP flag from Rust's parallel test runner.
        const CHILD: &str = "MLS_ACQUIRE_STOP_TEST_CHILD";
        if std::env::var_os(CHILD).is_none() {
            let status = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "acquire::tests::stop_interrupts_waiting_http_without_publishing",
                ])
                .env(CHILD, "1")
                .status()
                .unwrap();
            assert!(status.success());
            return;
        }
        let fixture = Fixture::new();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let cache = Cache::test_http(fixture.0.join("cache"));
        let task = thread::spawn(move || {
            let (_stream, _) = listener.accept().unwrap();
            crate::STOP.store(true, Ordering::SeqCst);
            thread::sleep(Duration::from_millis(300));
        });
        let error = cache
            .obtain(&format!("http://{address}/"), &expected(b"good"))
            .unwrap_err();
        assert!(error.to_string().contains("interrupted"));
        task.join().unwrap();
        assert!(
            !cache
                .root
                .join(expected(b"good").sha256)
                .join("fixture.bin")
                .exists()
        );
        crate::STOP.store(false, Ordering::SeqCst);
    }
    #[test]
    fn concurrent_obtain_and_stale_lock_file_reuse_verified_content() {
        let fixture = Fixture::new();
        let source = fixture.0.join("source");
        fs::write(&source, b"good").unwrap();
        let cache = fixture.cache(false);
        let mut tasks = Vec::new();
        for _ in 0..3 {
            let cache = cache.clone();
            let source = source.clone();
            tasks.push(thread::spawn(move || {
                cache
                    .obtain(source.to_str().unwrap(), &expected(b"good"))
                    .unwrap()
            }));
        }
        let paths: Vec<_> = tasks.into_iter().map(|task| task.join().unwrap()).collect();
        assert!(paths.iter().all(|path| path == &paths[0]));
        // Lock files intentionally persist. Only the OS lock lifetime matters.
        assert!(paths[0].parent().unwrap().join(".acquire.lock").exists());
        assert!(
            cache
                .obtain(source.to_str().unwrap(), &expected(b"good"))
                .is_ok()
        );
    }
    #[cfg(unix)]
    #[test]
    fn cache_links_do_not_read_or_quarantine_external_files() {
        use std::os::unix::fs::symlink;
        let fixture = Fixture::new();
        let external = fixture.0.join("external");
        fs::write(&external, b"good").unwrap();
        let cache = fixture.cache(false);
        let expected = expected(b"good");
        let directory = cache.root.join(&expected.sha256);
        fs::create_dir(&directory).unwrap();
        symlink(&external, directory.join(&expected.filename)).unwrap();
        assert!(cache.obtain(external.to_str().unwrap(), &expected).is_err());
        assert_eq!(fs::read(external).unwrap(), b"good");
    }
}
