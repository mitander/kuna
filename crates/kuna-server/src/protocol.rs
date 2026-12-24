//! Parses HTTP requests for cached objects, inspection and the WebDAV operations used by sccache.
//! Parsing a GET or PUT doesn't reserve any cache resources.
//!
//! Targets must match exact ASCII paths. The parser doesn't decode them into filesystem names.
//! It enforces stricter framing than `httparse`. Responses close the connection, so pipelining is
//! unsupported.

use kuna_core::Key;

/// Largest accepted HTTP head and capacity of each connection's request-prefix buffer.
pub(super) const HEADER_BYTES_MAX: usize = 8192;

/// HTTP line ending shared by strict request framing and response encoding.
pub(super) const HTTP_LINE_TERMINATOR: &[u8] = b"\r\n";

const HEADER_COUNT_MAX: usize = 128;
const HTTP_HEAD_TERMINATOR: &[u8] = b"\r\n\r\n";
const PREFIX: &str = "/rust-ci/v1/";

/// A validated target. It does not reserve cache space or permit opening files.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Route {
    /// One object identified by a validated cache key.
    Object(Key),
    /// A collection root or intermediate fanout directory, not an individual object.
    Collection,
    /// Read-only capture starting at the supplied entry slot, not a page number.
    Inspection(usize),
}

/// Why a target, request syntax or framing was rejected. The server chooses the HTTP status.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Error {
    /// Target did not match an accepted route.
    InvalidPath,
    /// Request head was malformed or incomplete.
    InvalidHeaders,
    /// Body framing did not satisfy the accepted request profile.
    UnsupportedFraming,
    /// The Expect header cannot be honored.
    UnsupportedExpectation,
    /// The requested WebDAV depth is not supported.
    UnsupportedDepth,
}

/// A case-sensitive method name. Recognizing it does not mean a route allows it.
/// Unknown spellings are `Unsupported`. MKCOL is recognized, but the server rejects creation.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Method {
    /// Retrieve an object or inspection response where the route permits it.
    Get,
    /// Upload a declared body to an object route.
    Put,
    /// Recognized collection creation method. Kuna does not create collections on request.
    Mkcol,
    /// Request WebDAV collection properties.
    Propfind,
    /// Method spelling outside the adapter's recognized set.
    Unsupported,
}

/// Validated request framing borrowed from the caller's complete head buffer.
/// The target still needs routing. A missing Content-Length is distinct from an explicit zero.
#[derive(Debug)]
pub(super) struct Head<'a> {
    /// Method classification, including [`Method::Unsupported`], before route checks.
    pub(super) method: Method,
    /// Borrowed request target before route validation.
    pub(super) target: &'a str,
    /// Declared body length, absent when no Content-Length was supplied.
    pub(super) content_length: Option<u64>,
}

/// Returns the first complete head's byte length with its terminator, or `None` if incomplete.
/// Ignores bytes after the head without validating syntax or framing.
pub(super) fn complete_head_bytes(received_bytes: &[u8]) -> Option<usize> {
    received_bytes
        .windows(HTTP_HEAD_TERMINATOR.len())
        .position(|bytes| bytes == HTTP_HEAD_TERMINATOR)
        .map(|offset| offset + HTTP_HEAD_TERMINATOR.len())
}

/// Parses only a complete head, at most 8192 bytes and 128 fields. Rejects duplicate lengths,
/// transfer encoding, nonidentity content encoding, expectations, and nonzero discovery depth.
/// PROPFIND requires exactly one `Depth: 0`. Marks unsupported methods without rejecting them here.
pub(super) fn parse(bytes: &[u8]) -> Result<Head<'_>, Error> {
    if bytes.len() > HEADER_BYTES_MAX
        || !bytes.ends_with(HTTP_HEAD_TERMINATOR)
        || bytes.starts_with(HTTP_LINE_TERMINATOR)
    {
        return Err(Error::InvalidHeaders);
    }

    // httparse also permits bare LF. Keep the stricter wire profile at this boundary.
    for (index, &byte) in bytes.iter().enumerate() {
        if (byte == b'\n' && (index == 0 || bytes[index - 1] != b'\r'))
            || (byte == b'\r' && bytes.get(index + 1) != Some(&b'\n'))
        {
            return Err(Error::InvalidHeaders);
        }
    }

    let mut headers = [httparse::EMPTY_HEADER; HEADER_COUNT_MAX];
    let mut parsed = httparse::Request::new(&mut headers);
    if parsed.parse(bytes).map_err(|_| Error::InvalidHeaders)?
        != httparse::Status::Complete(bytes.len())
    {
        return Err(Error::InvalidHeaders);
    }

    let method = match parsed.method {
        Some("GET") => Method::Get,
        Some("PUT") => Method::Put,
        Some("MKCOL") => Method::Mkcol,
        Some("PROPFIND") => Method::Propfind,
        _ => Method::Unsupported,
    };

    let mut content_length = None;
    let mut depth_count = 0;
    for header in parsed.headers.iter() {
        if !header
            .name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        {
            return Err(Error::InvalidHeaders);
        }

        let value = header.value;
        if header.name.eq_ignore_ascii_case("content-length") {
            if content_length.is_some() || value.is_empty() || !value.iter().all(u8::is_ascii_digit)
            {
                return Err(Error::InvalidHeaders);
            }

            let mut length = 0_u64;
            for &digit in value {
                length = length
                    .checked_mul(10)
                    .and_then(|length| length.checked_add(u64::from(digit - b'0')))
                    .ok_or(Error::InvalidHeaders)?;
            }
            content_length = Some(length);
        }

        if header.name.eq_ignore_ascii_case("transfer-encoding") {
            return Err(Error::UnsupportedFraming);
        }
        if header.name.eq_ignore_ascii_case("content-encoding")
            && !value.eq_ignore_ascii_case(b"identity")
        {
            return Err(Error::UnsupportedFraming);
        }
        if header.name.eq_ignore_ascii_case("expect") {
            return Err(Error::UnsupportedExpectation);
        }

        if header.name.eq_ignore_ascii_case("depth") {
            depth_count += 1;
            if value != b"0" {
                return Err(Error::UnsupportedDepth);
            }
        }
    }

    if method == Method::Propfind && depth_count != 1 {
        return Err(Error::UnsupportedDepth);
    }

    Ok(Head {
        method,
        target: parsed.path.ok_or(Error::InvalidHeaders)?,
        content_length,
    })
}

/// Matches exact probe, fanout, collection and inspection paths without decoding aliases.
/// Object fanout must match the key's first three digits. Inspection selectors must fit u32.
pub(super) fn route(path: &str) -> Result<Route, Error> {
    if path == "/_inspect" {
        return Ok(Route::Inspection(0));
    }
    if let Some(slot) = path.strip_prefix("/_inspect?slot=") {
        if slot.is_empty() || !slot.bytes().all(|byte| byte.is_ascii_digit()) {
            return Err(Error::InvalidPath);
        }
        return slot
            .parse::<u32>()
            .map(|slot| Route::Inspection(slot as usize))
            .map_err(|_| Error::InvalidPath);
    }

    if path == "/rust-ci/v1/.sccache_check" {
        return Ok(Route::Object(Key::Probe));
    }
    if matches!(path, "/" | "/rust-ci/" | "/rust-ci/v1/") {
        return Ok(Route::Collection);
    }

    let suffix = path
        .strip_prefix(PREFIX)
        .ok_or(Error::InvalidPath)?
        .as_bytes();
    if matches!(suffix.len(), 2 | 4 | 6) {
        for &[digit, separator] in suffix.as_chunks::<2>().0 {
            if !(digit.is_ascii_digit() || (b'a'..=b'f').contains(&digit)) || separator != b'/' {
                return Err(Error::InvalidPath);
            }
        }
        return Ok(Route::Collection);
    }

    if suffix.len() != 70 || suffix[1] != b'/' || suffix[3] != b'/' || suffix[5] != b'/' {
        return Err(Error::InvalidPath);
    }

    let key_bytes = &suffix[6..];
    if key_bytes[0] != suffix[0] || key_bytes[1] != suffix[2] || key_bytes[2] != suffix[4] {
        return Err(Error::InvalidPath);
    }

    let key = Key::object(key_bytes).ok_or(Error::InvalidPath)?;
    Ok(Route::Object(key))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_probe_fanout_and_path_boundaries() {
        assert_eq!(
            route("/rust-ci/v1/.sccache_check"),
            Ok(Route::Object(Key::Probe))
        );

        for path in [
            "/",
            "/rust-ci/",
            "/rust-ci/v1/",
            "/rust-ci/v1/a/",
            "/rust-ci/v1/a/b/",
            "/rust-ci/v1/a/b/c/",
        ] {
            assert_eq!(route(path), Ok(Route::Collection));
        }

        for byte in b"0123456789abcdef" {
            let key = std::str::from_utf8(&[*byte; 64]).unwrap().to_owned();
            let path = format!(
                "{PREFIX}{}/{}/{}/{key}",
                *byte as char, *byte as char, *byte as char
            );
            assert_eq!(
                route(&path),
                Ok(Route::Object(Key::object(&[*byte; 64]).unwrap()))
            );

            let wrong = format!("{PREFIX}x/{}/{}/{key}", *byte as char, *byte as char);
            assert_eq!(route(&wrong), Err(Error::InvalidPath));
        }

        for path in [
            "/rust-ci/v1/../../etc/passwd",
            "/rust-ci/v1/%2e%2e/",
            "/rust-ci/v1/A/",
            "/rust-ci/v1/ab",
            "/rust-ci/v1/a//b",
            "/rust-ci/v1/a/g/",
            "/rust-ci/v1/a/b/c/d/",
            "/_inspect?slot=+1",
            "/_inspect?slot=4294967296",
            "/_inspect?slot=",
        ] {
            assert_eq!(route(path), Err(Error::InvalidPath));
        }

        assert_eq!(
            route("/_inspect?slot=4294967295"),
            Ok(Route::Inspection(u32::MAX as usize))
        );
    }

    #[test]
    fn unit_complete_head_bytes_detects_only_the_first_boundary() {
        let head = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n";
        for prefix_bytes in 0..head.len() {
            assert_eq!(complete_head_bytes(&head[..prefix_bytes]), None);
        }
        assert_eq!(complete_head_bytes(head), Some(head.len()));

        let mut received = head.to_vec();
        received.extend_from_slice(b"body\r\n\r\n");
        assert_eq!(complete_head_bytes(&received), Some(head.len()));
        assert_eq!(complete_head_bytes(b"GET / HTTP/1.1\n\n"), None);

        let malformed = b"invalid\r\n\r\n";
        assert_eq!(complete_head_bytes(malformed), Some(malformed.len()));
        assert!(matches!(parse(malformed), Err(Error::InvalidHeaders)));
    }

    #[test]
    fn unit_header_spaces_and_tabs_are_optional_only_at_value_edges() {
        let head = parse(
            b"PROPFIND / HTTP/1.1\r\nDepth:\t 0 \t\r\nContent-Length: \t12\t \r\nContent-Encoding:\t IdEnTiTy \t\r\n\r\n",
        )
        .unwrap();
        assert_eq!(head.content_length, Some(12));

        for (field, expected) in [
            ("Content-Length: \t ", Error::InvalidHeaders),
            ("Content-Length: 1 2", Error::InvalidHeaders),
            ("Content-Length: 1\t2", Error::InvalidHeaders),
            ("Content-Encoding: \t", Error::UnsupportedFraming),
            ("Content-Encoding: iden tity", Error::UnsupportedFraming),
            ("Depth: \t ", Error::UnsupportedDepth),
            ("Depth: 0\t0", Error::UnsupportedDepth),
        ] {
            let request = format!("GET /_inspect HTTP/1.1\r\n{field}\r\n\r\n");
            assert_eq!(
                parse(request.as_bytes()).unwrap_err(),
                expected,
                "{field:?}"
            );
        }
    }

    #[test]
    fn unit_strict_framing_and_header_boundaries() {
        for headers in [
            "Content-Length: 1\r\nContent-Length: 1",
            "Content-Length: +1",
            "Content-Length: -1",
            "Content-Length:",
            "Content-Length: 18446744073709551616",
            "Transfer-Encoding: chunked",
            "Content-Length: 1\r\nTransfer-Encoding: identity",
            "Content-Encoding: gzip",
            "Expect: 100-continue",
            "Bad_Name: x",
            "X: a\r\n b",
        ] {
            assert!(
                parse(format!("PUT / HTTP/1.1\r\n{headers}\r\n\r\n").as_bytes()).is_err(),
                "{headers}"
            );
        }

        for headers in ["", "Depth: infinity\r\n", "Depth: 0\r\nDepth: 0\r\n"] {
            assert!(parse(format!("PROPFIND / HTTP/1.1\r\n{headers}\r\n").as_bytes()).is_err());
        }

        assert_eq!(
            parse(b"PROPFIND / HTTP/1.1\r\nDepth: 0\r\nContent-Length: 0\r\n\r\n")
                .unwrap()
                .content_length,
            Some(0)
        );
        for malformed in [
            b"\r\nGET / HTTP/1.1\r\n\r\n".as_slice(),
            b"PUT / HTTP/1.1\nContent-Length: 1\n\n",
            b"GET / HTTP/1.1\rX: value\r\n\r\n",
        ] {
            assert!(matches!(parse(malformed), Err(Error::InvalidHeaders)));
        }

        let base = "GET / HTTP/1.1\r\nX: ";
        let maximum = format!(
            "{base}{}\r\n\r\n",
            "a".repeat(HEADER_BYTES_MAX - base.len() - 4)
        );
        assert!(parse(maximum.as_bytes()).is_ok());
        assert!(parse(format!("{maximum}x").as_bytes()).is_err());

        let too_many = format!(
            "GET / HTTP/1.1\r\n{}\r\n",
            "X: a\r\n".repeat(HEADER_COUNT_MAX + 1)
        );
        assert!(parse(too_many.as_bytes()).is_err());
    }
}
