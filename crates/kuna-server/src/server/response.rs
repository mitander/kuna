//! Response definitions, bounded HTTP encoding and collection discovery XML.
//!
//! Handlers select responses without assembling wire fields. This module owns status, body text,
//! content types and CRLF framing, not socket progress or request resources.
//! Collection targets must already have passed protocol routing.

use std::{
    fmt,
    io::{Cursor, Write as _},
};

use super::Error;
use crate::protocol::HTTP_LINE_TERMINATOR;

/// Maximum encoded collection size, including template whitespace and the routed target.
pub(super) const COLLECTION_BYTES_MAX: usize = 1024;

/// A complete buffered response without socket state or request resources.
/// Private fields keep status, body and content type defined by this module.
#[derive(Clone, Copy)]
pub(super) struct Message<'a> {
    status: u16,
    body: &'a [u8],
    content_type: &'static str,
}

/// Rejects an HTTP head that does not satisfy the accepted request profile.
pub(super) const INVALID_REQUEST: Message<'static> = Message::text(400, b"invalid request\n");

/// Rejects body bytes that do not match the route's framing requirements.
pub(super) const INVALID_BODY: Message<'static> = Message::text(400, b"");

/// Rejects an unrecognized or invalid request target.
pub(super) const NOT_FOUND: Message<'static> = Message::text(404, b"not found\n");

/// Reports a valid object key with no visible value.
pub(super) const OBJECT_NOT_FOUND: Message<'static> = Message::text(404, b"");

/// Rejects a method or body profile not allowed by the selected route.
pub(super) const METHOD_NOT_ALLOWED: Message<'static> = Message::text(405, b"");

/// Rejects admission when another upload owns the same key.
pub(super) const UPLOAD_CONFLICT: Message<'static> = Message::text(409, b"upload rejected\n");

/// Rejects an upload without a declared content length.
pub(super) const LENGTH_REQUIRED: Message<'static> = Message::text(411, b"");

/// Rejects a collection request body above its accepted byte limit.
pub(super) const COLLECTION_TOO_LARGE: Message<'static> = Message::text(413, b"");

/// Rejects upload admission when the declared object exceeds its byte limit.
pub(super) const UPLOAD_TOO_LARGE: Message<'static> = Message::text(413, b"upload rejected\n");

/// Rejects a request whose head or buffered collection body cannot fit the request-prefix buffer.
pub(super) const HEAD_TOO_LARGE: Message<'static> = Message::text(431, b"");

/// Reports an I/O failure opening or reading a pinned value.
pub(super) const READ_FAILED: Message<'static> = Message::text(500, b"read failed\n");

/// Reports a structurally invalid object envelope or file length.
pub(super) const CORRUPT_OBJECT: Message<'static> = Message::text(500, b"corrupt object\n");

/// Reports disagreement between the file envelope and pinned metadata.
pub(super) const CORRUPT_METADATA: Message<'static> = Message::text(500, b"corrupt metadata\n");

/// Reports a body digest mismatch before any successful download response is sent.
pub(super) const CHECKSUM_MISMATCH: Message<'static> = Message::text(500, b"checksum mismatch\n");

/// Rejects reader admission without acquiring a pin.
pub(super) const READ_UNAVAILABLE: Message<'static> = Message::text(503, b"");

/// Rejects upload admission for failures other than a conflict or oversized object.
pub(super) const UPLOAD_REJECTED: Message<'static> = Message::text(507, b"upload rejected\n");

/// Reports failure to create the admitted upload's private file.
pub(super) const FILE_CREATION_FAILED: Message<'static> =
    Message::text(507, b"file creation failed\n");

/// Reports an observed publication failure after metadata settlement.
pub(super) const PUBLICATION_FAILED: Message<'static> = Message::text(507, b"publication failed\n");

/// Acknowledges successful publication after metadata application.
pub(super) const UPLOAD_CREATED: Message<'static> = Message::text(201, b"");

struct Head<'a> {
    status: u16,
    reason: &'static str,
    body_bytes: u64,
    content_type: Option<&'a str>,
}

impl<'a> Message<'a> {
    const fn text(status: u16, body: &'a [u8]) -> Self {
        Self { status, body, content_type: "text/plain" }
    }

    /// Encodes the complete head and body and returns the number of bytes written.
    /// If the buffer is too small, returns `ResponseTooLarge`. Discard any partial output.
    /// Does not move request resources. The caller still manages phases and releases resources.
    pub(super) fn encode(self, buffer: &mut [u8]) -> Result<usize, Error> {
        let head_bytes = Head {
            status: self.status,
            reason: "Result",
            body_bytes: self.body.len() as u64,
            content_type: Some(self.content_type),
        }
        .encode(buffer)?;
        if self.body.len() > buffer.len() - head_bytes {
            return Err(Error::ResponseTooLarge);
        }

        let used_bytes = head_bytes + self.body.len();
        buffer[head_bytes..used_bytes].copy_from_slice(self.body);
        Ok(used_bytes)
    }
}

/// Describes a successful inspection response borrowing already-encoded JSON bytes.
pub(super) fn inspection(body: &[u8]) -> Message<'_> {
    Message {
        status: 200,
        body,
        content_type: "application/json",
    }
}

/// Encodes collection discovery XML and returns a response borrowing the encoded body.
/// The target must have passed collection routing. Arbitrary text would need XML escaping.
/// If the buffer is too small, returns `ResponseTooLarge`. Discard any partial output.
pub(super) fn collection<'a>(buffer: &'a mut [u8], target: &str) -> Result<Message<'a>, Error> {
    let mut output = Cursor::new(&mut *buffer);
    write!(
        output,
        include_str!("response/collection.xml"),
        target = target
    )
    .map_err(|_| Error::ResponseTooLarge)?;
    let body_bytes = usize::try_from(output.position())
        .expect("successful collection encoding stays within the supplied slice");
    Ok(Message {
        status: 207,
        body: &buffer[..body_bytes],
        content_type: "application/xml",
    })
}

/// Encodes a successful GET head with the full body length and returns the head's byte length.
/// A too-small buffer leaves request ownership unchanged. Discard any partial output.
pub(super) fn encode_download_head(buffer: &mut [u8], body_bytes: u64) -> Result<usize, Error> {
    Head {
        status: 200,
        reason: "OK",
        body_bytes,
        content_type: None,
    }
    .encode(buffer)
}

impl Head<'_> {
    fn encode(&self, buffer: &mut [u8]) -> Result<usize, Error> {
        let mut output = Cursor::new(buffer);
        write_line(
            &mut output,
            format_args!("HTTP/1.1 {} {}", self.status, self.reason),
        )?;
        write_line(
            &mut output,
            format_args!("Content-Length: {}", self.body_bytes),
        )?;
        if let Some(content_type) = self.content_type {
            write_line(&mut output, format_args!("Content-Type: {content_type}"))?;
        }
        write_line(&mut output, format_args!("Connection: close"))?;
        write_line(&mut output, format_args!(""))?;
        Ok(usize::try_from(output.position())
            .expect("successful head encoding stays within the supplied slice"))
    }
}

fn write_line(output: &mut Cursor<&mut [u8]>, line: fmt::Arguments<'_>) -> Result<(), Error> {
    output
        .write_fmt(line)
        .map_err(|_| Error::ResponseTooLarge)?;
    output
        .write_all(HTTP_LINE_TERMINATOR)
        .map_err(|_| Error::ResponseTooLarge)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn assert_bounded_encoding(
        expected: &[u8],
        encode: impl Fn(&mut [u8]) -> Result<usize, Error>,
    ) {
        let mut buffer = vec![0; expected.len() + 1];
        for capacity in 0..=buffer.len() {
            let result = encode(&mut buffer[..capacity]);
            if capacity < expected.len() {
                assert!(matches!(result, Err(Error::ResponseTooLarge)));
            } else {
                let used_bytes = result.unwrap();
                assert_eq!(used_bytes, expected.len());
                assert_eq!(&buffer[..used_bytes], expected);
            }
        }
    }

    #[test]
    fn unit_response_encoders_preserve_framing_and_capacity() {
        let buffered = concat!(
            "HTTP/1.1 200 Result\r\nContent-Length: 2\r\n",
            "Content-Type: application/json\r\nConnection: close\r\n\r\n{}",
        )
        .as_bytes();
        assert_bounded_encoding(buffered, |buffer| inspection(b"{}").encode(buffer));

        let streamed = concat!(
            "HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551615\r\n",
            "Connection: close\r\n\r\n",
        )
        .as_bytes();
        assert_bounded_encoding(streamed, |buffer| encode_download_head(buffer, u64::MAX));
    }

    #[test]
    fn unit_named_responses_preserve_status_and_body() {
        let cases: &[(Message<'_>, u16, &[u8])] = &[
            (INVALID_REQUEST, 400, b"invalid request\n"),
            (INVALID_BODY, 400, b""),
            (NOT_FOUND, 404, b"not found\n"),
            (OBJECT_NOT_FOUND, 404, b""),
            (METHOD_NOT_ALLOWED, 405, b""),
            (UPLOAD_CONFLICT, 409, b"upload rejected\n"),
            (LENGTH_REQUIRED, 411, b""),
            (COLLECTION_TOO_LARGE, 413, b""),
            (UPLOAD_TOO_LARGE, 413, b"upload rejected\n"),
            (HEAD_TOO_LARGE, 431, b""),
            (READ_FAILED, 500, b"read failed\n"),
            (CORRUPT_OBJECT, 500, b"corrupt object\n"),
            (CORRUPT_METADATA, 500, b"corrupt metadata\n"),
            (CHECKSUM_MISMATCH, 500, b"checksum mismatch\n"),
            (READ_UNAVAILABLE, 503, b""),
            (UPLOAD_REJECTED, 507, b"upload rejected\n"),
            (FILE_CREATION_FAILED, 507, b"file creation failed\n"),
            (PUBLICATION_FAILED, 507, b"publication failed\n"),
            (UPLOAD_CREATED, 201, b""),
        ];
        let mut buffer = [0; 256];
        for &(message, status, body) in cases {
            let used_bytes = message.encode(&mut buffer).unwrap();
            let mut headers = [httparse::EMPTY_HEADER; 4];
            let mut parsed = httparse::Response::new(&mut headers);
            let httparse::Status::Complete(head_bytes) =
                parsed.parse(&buffer[..used_bytes]).unwrap()
            else {
                panic!("encoded response must have a complete HTTP head");
            };
            let content_length = parsed
                .headers
                .iter()
                .find(|header| header.name == "Content-Length")
                .unwrap()
                .value;
            let content_type = parsed
                .headers
                .iter()
                .find(|header| header.name == "Content-Type")
                .unwrap()
                .value;

            assert_eq!(parsed.code, Some(status));
            assert_eq!(parsed.reason, Some("Result"));
            assert_eq!(&buffer[head_bytes..used_bytes], body);
            assert_eq!(content_length, body.len().to_string().as_bytes());
            assert_eq!(content_type, b"text/plain");
        }
    }

    #[test]
    fn unit_collection_encoding_rejects_partial_output_and_fits_its_budget() {
        let target = "/rust-ci/v1/a/b/c/";
        let mut buffer = [0; COLLECTION_BYTES_MAX];
        let body_bytes = collection(&mut buffer, target).unwrap().body.len();
        for capacity in 0..body_bytes {
            assert!(matches!(
                collection(&mut buffer[..capacity], target),
                Err(Error::ResponseTooLarge)
            ));
        }
        assert!(collection(&mut buffer[..body_bytes], target).is_ok());
    }
}
