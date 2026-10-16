const std = @import("std");

const source_directory = "research/executable-design/";

comptime {
    const required_version = std.mem.trim(u8, @embedFile(".zigversion"), "\n");
    if (!std.mem.eql(u8, @import("builtin").zig_version_string, required_version))
        @compileError("use the exact compiler version in .zigversion");
}

pub fn build(builder: *std.Build) void {
    const target = builder.standardTargetOptions(.{});
    const host = builder.graph.host;
    const check = builder.step("check", "Format, policy, inline units and bounded simulation (no sockets)");
    const unit = builder.step("unit", "Run inline owner-local tests");
    const simulate = builder.step("sim", "Run production-core simulation properties and semantic snapshots");
    const native = builder.step("native", "Run the built artifact against real sockets and filesystem");
    const tidy = builder.step("tidy", "Enforce declared stdx replacements and mechanical naming rules");

    const server = executable(builder, "stuva-prototype", "server.zig", target);
    const replay = executable(builder, "stuva-replay", "replay.zig", host);
    const checker = executable(builder, "stuva-tidy", "tidy.zig", host);
    builder.installArtifact(server);
    builder.installArtifact(replay);

    const units = builder.addTest(.{
        .root_module = builder.createModule(.{
            .root_source_file = builder.path(source_directory ++ "unit_tests.zig"),
            .target = host,
            .optimize = .Debug,
        }),
        .filters = &.{"unit:"},
    });
    unit.dependOn(&builder.addRunArtifact(units).step);
    const simulations = builder.addTest(.{
        .root_module = builder.createModule(.{
            .root_source_file = builder.path(source_directory ++ "simulation.zig"),
            .target = host,
            .optimize = .Debug,
        }),
        .filters = &.{"sim:"},
    });
    simulate.dependOn(&builder.addRunArtifact(simulations).step);

    // Discover every flat prototype source, so a newly added file cannot silently
    // escape fmt/tidy. A nested source tree requires an explicit scope change here.
    var paths: std.ArrayList([]const u8) = .empty;
    paths.append(builder.allocator, "build.zig") catch @panic("out of memory");
    const directory = builder.build_root.handle.openDir(builder.graph.io, source_directory, .{ .iterate = true }) catch @panic("cannot open source directory");
    defer directory.close(builder.graph.io);
    var iterator = directory.iterate();
    while (iterator.next(builder.graph.io) catch @panic("cannot enumerate source directory")) |entry| {
        if (entry.kind != .file or !std.mem.endsWith(u8, entry.name, ".zig")) continue;
        if (paths.items.len >= 128) @panic("source discovery bound exceeded");
        paths.append(builder.allocator, builder.fmt("{s}{s}", .{ source_directory, entry.name })) catch @panic("out of memory");
    }
    std.mem.sort([]const u8, paths.items, {}, less_than);
    var source_hash = std.crypto.hash.sha2.Sha256.init(.{});
    for (paths.items) |path| {
        const contents = builder.build_root.handle.readFileAlloc(builder.graph.io, path, builder.allocator, .limited(512 * 1024)) catch @panic("cannot bind replay source");
        source_hash.update(path);
        source_hash.update(&.{0});
        source_hash.update(contents);
    }
    const snapshot = builder.build_root.handle.readFileAlloc(builder.graph.io, source_directory ++ "snapshots/cancel_reuse.json", builder.allocator, .limited(4096)) catch @panic("cannot bind snapshot");
    source_hash.update(snapshot);
    const options = builder.addOptions();
    options.addOption([]const u8, "source_sha256", &std.fmt.bytesToHex(source_hash.finalResult(), .lower));
    replay.root_module.addOptions("build_options", options);

    const policy = builder.addRunArtifact(checker);
    for (paths.items) |path| policy.addFileArg(builder.path(path));
    tidy.dependOn(&policy.step);
    const format = builder.addFmt(.{ .paths = paths.items, .check = true });
    check.dependOn(&format.step);
    check.dependOn(tidy);
    check.dependOn(unit);
    check.dependOn(simulate);
    check.dependOn(builder.getInstallStep());

    const native_run = builder.addSystemCommand(&.{"python3"});
    native_run.addFileArg(builder.path(source_directory ++ "test_server.py"));
    native_run.addArgs(&.{"--binary"});
    native_run.addArtifactArg(server);
    native_run.setEnvironmentVariable("PYTHONDONTWRITEBYTECODE", "1");
    native.dependOn(&native_run.step);
    // The existing proxy is the fault injector for client qualification. Keep
    // its partial-transfer and credential-redaction checks in the real-OS lane.
    const proxy_tests = builder.addSystemCommand(&.{ "python3", "-m", "unittest", "discover", "-s", "research/cache-client", "-p", "test_trace_proxy.py" });
    proxy_tests.setEnvironmentVariable("PYTHONDONTWRITEBYTECODE", "1");
    native.dependOn(&proxy_tests.step);

    const explore = builder.step("explore", "Replay a bounded prefix: -- SEED EVENTS [DEBUG_STAGE]");
    const replay_run = builder.addRunArtifact(replay);
    if (builder.args) |args| replay_run.addArgs(args);
    explore.dependOn(&replay_run.step);
}

fn executable(builder: *std.Build, name: []const u8, file: []const u8, target: std.Build.ResolvedTarget) *std.Build.Step.Compile {
    return builder.addExecutable(.{
        .name = name,
        .root_module = builder.createModule(.{
            .root_source_file = builder.path(builder.fmt("{s}{s}", .{ source_directory, file })),
            .target = target,
            .optimize = .ReleaseSafe,
            .link_libc = true,
        }),
    });
}

fn less_than(_: void, left: []const u8, right: []const u8) bool {
    return std.mem.lessThan(u8, left, right);
}
