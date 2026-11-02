//! Admission classification at the HTTP boundary.

use super::*;

fn rejection_status(rejection: Result<response::Message<'_>, Error>) -> Result<u16, Error> {
    let message = rejection?;
    let mut buffer = [0; 256];
    let used_bytes = message.encode(&mut buffer).unwrap();
    let mut headers = [httparse::EMPTY_HEADER; 4];
    let mut parsed = httparse::Response::new(&mut headers);
    assert!(matches!(
        parsed.parse(&buffer[..used_bytes]).unwrap(),
        httparse::Status::Complete(_)
    ));
    Ok(parsed.code.unwrap())
}

#[test]
fn unit_admission_rejects_operating_failures_and_propagates_invariant_failures() {
    for (failure, upload_status, read_status) in [
        (Failure::InvalidConfig, None, None),
        (Failure::Allocation, None, None),
        (Failure::Busy, Some(409), None),
        (Failure::Capacity, Some(507), None),
        (Failure::MetadataFull, Some(507), None),
        (Failure::UploadsFull, Some(507), None),
        (Failure::ReadersFull, None, Some(503)),
        (Failure::Oversize, Some(413), None),
        (Failure::Stale, None, None),
        (Failure::Length, None, None),
        (Failure::State, None, None),
        (Failure::Exhausted, Some(507), Some(503)),
    ] {
        assert_eq!(
            rejection_status(upload_rejection(Error::Core(failure))),
            upload_status.ok_or(Error::Core(failure)),
            "upload admission: {failure:?}"
        );
        assert_eq!(
            rejection_status(read_rejection(failure)),
            read_status.ok_or(Error::Core(failure)),
            "read admission: {failure:?}"
        );
    }
    assert_eq!(rejection_status(upload_rejection(Error::Io)), Ok(507));
    assert_eq!(
        rejection_status(upload_rejection(Error::State)),
        Err(Error::State)
    );
}
