//! Bounded serialization into caller-owned storage. Failed output is never a partial success.

use std::io::Cursor;

use serde::Serialize;

/// Serializes plain diagnostic records without a growing output buffer. A serialization error
/// invalidates all partial bytes. Custom `Serialize` implementations own their own allocation policy.
pub(super) fn encode<'a, T: Serialize>(
    buffer: &'a mut [u8],
    value: &T,
) -> Result<&'a [u8], serde_json::Error> {
    let mut output = Cursor::new(&mut *buffer);
    serde_json::to_writer(&mut output, value)?;
    let used_bytes = output.position() as usize;
    Ok(&buffer[..used_bytes])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_json_output_at_every_buffer_boundary() {
        #[derive(Serialize)]
        struct Example {
            value: u32,
        }

        let expected = b"{\"value\":7}";
        let mut buffer = [0; 64];
        for capacity in 0..=buffer.len() {
            let result = encode(&mut buffer[..capacity], &Example { value: 7 });
            if capacity < expected.len() {
                assert!(result.is_err());
            } else {
                assert_eq!(result.unwrap(), expected);
            }
        }
    }
}
