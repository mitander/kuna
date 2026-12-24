//! Extract the Markdown syntax used by the isolated Python link and diagram checker.
//! Each record names the construct, its one-based source line and its text or destination.

use std::{
    collections::BTreeSet,
    io::{self, Read as _},
};

use pulldown_cmark::{BrokenLink, CodeBlockKind, Event, LinkType, Options, Parser, Tag, TagEnd};

/// Reads one UTF-8 page on stdin and writes its records as JSON. Never follows links.
pub(super) fn extract() -> Result<(), String> {
    let mut text = String::new();
    io::stdin()
        .read_to_string(&mut text)
        .map_err(|error| error.to_string())?;
    serde_json::to_writer(io::stdout().lock(), &records(&text)).map_err(|error| error.to_string())
}

fn records(text: &str) -> Vec<(&'static str, usize, String)> {
    let starts: Vec<_> = std::iter::once(0)
        .chain(text.match_indices('\n').map(|(index, _)| index + 1))
        .collect();
    let line = |offset| starts.partition_point(|&start| start <= offset);

    // Report unresolved references without resolving them. In [a][b](path), [b] can still
    // start an inline link. A definition after paragraph text is a shortcut plus ':' to CommonMark.
    let mut unresolved = BTreeSet::new();
    let broken = |link: BrokenLink<'_>| {
        let prefix = &text[starts[line(link.span.start) - 1]..link.span.start];
        let definition =
            prefix.len() <= 3 && prefix.trim().is_empty() && text[link.span.end..].starts_with(':');
        if definition || matches!(link.link_type, LinkType::Reference | LinkType::Collapsed) {
            unresolved.insert(line(link.span.start));
        }
        None
    };
    let parser = Parser::new_with_broken_link_callback(text, Options::ENABLE_TABLES, Some(broken));
    let mut references: BTreeSet<_> = parser
        .reference_definitions()
        .iter()
        .map(|(_, def)| line(def.span.start))
        .collect();
    let mut records = Vec::new();
    let mut heading = None;
    let mut events = parser.into_offset_iter();
    while let Some((event, span)) = events.next() {
        match event {
            Event::Start(Tag::Heading { .. }) => heading = Some(String::new()),
            Event::End(TagEnd::Heading(_)) => {
                let title = heading
                    .take()
                    .expect("pulldown-cmark balances heading events");
                records.push(("heading", line(span.start), title));
            }
            Event::Text(value) | Event::Code(value) => {
                if let Some(title) = &mut heading {
                    title.push_str(&value);
                }
            }
            Event::SoftBreak | Event::HardBreak => {
                if let Some(title) = &mut heading {
                    title.push(' ');
                }
            }
            Event::Html(html) | Event::InlineHtml(html) => {
                records.push(("html", line(span.start), html.into_string()));
            }
            Event::Start(
                Tag::Link { link_type, dest_url, .. } | Tag::Image { link_type, dest_url, .. },
            ) => match link_type {
                LinkType::Inline => {
                    records.push(("link", line(span.start), dest_url.into_string()))
                }
                LinkType::Autolink | LinkType::Email => {}
                _ => {
                    references.insert(line(span.start));
                }
            },
            Event::Start(Tag::CodeBlock(CodeBlockKind::Fenced(info))) => {
                let diagram = info.split_whitespace().eq(["text", "diagram"]);
                let mut body = String::new();
                let mut content_end = span.end;
                if let Some(first_break) = text[span.clone()].find('\n') {
                    content_end = span.start + first_break + 1;
                }
                for (event, range) in events.by_ref() {
                    let Event::Text(row) = event else { break };
                    content_end = range.end;
                    if diagram {
                        body.push_str(&row);
                    }
                }

                // CommonMark can end the block implicitly. After the last literal row there
                // may still be a quote prefix, so look for the actual fence, not just bytes.
                let opening = &text[span.start..span.start + 3];
                let closed = text[content_end..span.end].trim_end().ends_with(opening);
                if !closed {
                    records.push(("unclosed", line(span.start), String::new()));
                } else if diagram {
                    records.push(("diagram", line(span.start), body));
                }
            }
            _ => {}
        }
    }
    references.extend(unresolved);
    for number in references {
        records.push(("reference", number, String::new()));
    }
    records
}
