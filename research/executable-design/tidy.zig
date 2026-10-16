const std = @import("std");
const stdx = @import("stdx.zig");

const Token = struct { tag: std.zig.Token.Tag, text: []const u8, offset: usize };
const Finding = struct { offset: usize, reason: []const u8, replacement: ?[]const u8 = null };

// Deliberately lexical, not a second Zig compiler. Canonical std imports and
// rejection of restricted namespace aliases make the replacement rule auditable.
fn check_source(allocator: std.mem.Allocator, source: [:0]const u8, wrapper_owner: bool) !?Finding {
    var tokens: std.ArrayList(Token) = .empty;
    defer tokens.deinit(allocator);
    var tokenizer = std.zig.Tokenizer.init(source);
    while (true) {
        const token = tokenizer.next();
        if (token.tag == .eof) break;
        if (token.tag == .doc_comment or token.tag == .container_doc_comment) continue;
        try tokens.append(allocator, .{ .tag = token.tag, .text = source[token.loc.start..token.loc.end], .offset = token.loc.start });
    }
    const list = tokens.items;
    for (list, 0..) |token, index| {
        if (token.tag == .identifier and std.mem.startsWith(u8, token.text, "@\"")) {
            const decoded = try std.zig.string_literal.parseAlloc(allocator, token.text[1..]);
            defer allocator.free(decoded);
            if (std.mem.eql(u8, decoded, "std")) return .{ .offset = token.offset, .reason = "references to std use its unescaped canonical name" };
        }
        if (token.tag == .builtin and std.mem.eql(u8, token.text, "@import")) {
            if (index + 3 >= list.len or list[index + 2].tag != .string_literal or list[index + 3].tag != .r_paren or
                std.mem.indexOfScalar(u8, list[index + 2].text, '\\') != null)
                return .{ .offset = token.offset, .reason = "imports use one unescaped string literal" };
            if (std.mem.eql(u8, list[index + 2].text, "\"std\"")) {
                if (index < 3 or list[index - 3].tag != .keyword_const or
                    !std.mem.eql(u8, list[index - 2].text, "std") or list[index - 1].tag != .equal or
                    index + 4 >= list.len or list[index + 4].tag != .semicolon)
                    return .{ .offset = token.offset, .reason = "use the canonical const std = @import(\"std\") binding" };
            }
        }
        if (token.tag == .keyword_fn and index + 1 < list.len and list[index + 1].tag == .identifier) {
            const name = list[index + 1].text;
            // Type factories are not currently needed. Add an explicit rule and
            // tests if one becomes necessary, rather than silently exempting names.
            for (name) |byte| {
                if (std.ascii.isUpper(byte)) return .{ .offset = token.offset, .reason = "function names use snake_case" };
            }
        }
        if (wrapper_owner or token.tag != .identifier or !std.mem.eql(u8, token.text, "std")) continue;
        // The declaration's binding is not an expression referring to std.
        if (index > 0 and list[index - 1].tag == .keyword_const) continue;
        var path_buffer: [256]u8 = undefined;
        var path_len: usize = 3;
        @memcpy(path_buffer[0..3], "std");
        var end = index + 1;
        while (end + 1 < list.len and list[end].tag == .period and list[end + 1].tag == .identifier) : (end += 2) {
            const part = list[end + 1].text;
            if (std.mem.startsWith(u8, part, "@\"")) return .{ .offset = token.offset, .reason = "stdlib selectors use unescaped identifiers" };
            if (path_len + part.len + 1 > path_buffer.len) return error.PathTooLong;
            path_buffer[path_len] = '.';
            @memcpy(path_buffer[path_len + 1 ..][0..part.len], part);
            path_len += part.len + 1;
        }
        const path = path_buffer[0..path_len];
        for (stdx.replacements) |rule| {
            const exact = std.mem.eql(u8, path, rule.stdlib_path);
            const restricted_namespace = std.mem.startsWith(u8, rule.stdlib_path, path) and
                rule.stdlib_path.len > path.len and rule.stdlib_path[path.len] == '.';
            if (exact or restricted_namespace) return .{
                .offset = token.offset,
                .reason = if (exact) rule.reason else "do not alias or reflect a namespace containing a replaced API",
                .replacement = rule.replacement,
            };
        }
    }
    return null;
}

pub fn main(init: std.process.Init) !void {
    var arguments = std.process.Args.Iterator.init(init.minimal.args);
    _ = arguments.next();
    var failed = false;
    var file_count: usize = 0;
    while (arguments.next()) |path| {
        file_count += 1;
        if (file_count > 128) return error.TooManyFiles;
        const source = try std.Io.Dir.cwd().readFileAllocOptions(init.io, path, init.gpa, .limited(512 * 1024), .of(u8), 0);
        defer init.gpa.free(source);
        const wrapper_owner = std.mem.eql(u8, std.fs.path.basename(path), "stdx.zig");
        if (try check_source(init.gpa, source, wrapper_owner)) |finding| {
            const line = std.mem.count(u8, source[0..finding.offset], "\n") + 1;
            std.debug.print("{s}:{d}: {s}", .{ path, line, finding.reason });
            if (finding.replacement) |replacement| std.debug.print(". Use stdx.{s}", .{replacement});
            std.debug.print("\n", .{});
            failed = true;
        }
    }
    if (file_count == 0) return error.ExpectedSourceFiles;
    if (failed) return error.TidyFailed;
}

test "unit: replacement rules reject direct use and alias routes, not comments or strings" {
    const forbidden = [_][:0]const u8{
        "const std = @import(\"std\"); fn bad() void { std.json.Stringify.value(1, .{}, writer); }",
        "const json = std.json;",
        "const stringify = std.json.Stringify;",
        "const alias = std;",
        "const other = @import(\"std\");",
        "const value = @field(std, \"json\");",
        "fn badName() void {}",
        "const library = @import(name);",
        "const std = @import(\"std\" ++ \"\");",
        "const std = @import(\"\\x73td\");",
        "const x = std.@\"json\".Stringify.value;",
        "const std = @import(\"std\").json.Stringify; const encode = std.value;",
        "const encode = @\"std\".json.Stringify.value;",
        "const encode = @\"\\x73td\".json.Stringify.value;",
    };
    for (forbidden) |source| try std.testing.expect((try check_source(std.testing.allocator, source, false)) != null);
    const allowed = [_][:0]const u8{
        "const std = @import(\"std\"); const Allocator = std.mem.Allocator;",
        "const message = \"std.json.Stringify.value\"; // std.json.Stringify.value()",
        "fn good_name() void { _ = stdx.json_encode(buffer, value); }",
    };
    for (allowed) |source| try std.testing.expectEqual(null, try check_source(std.testing.allocator, source, false));
    try std.testing.expectEqual(null, try check_source(std.testing.allocator, forbidden[0], true));
}
