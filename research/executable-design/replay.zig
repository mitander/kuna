const std = @import("std");
const builtin = @import("builtin");
const identity = @import("build_options");
const simulation = @import("simulation.zig");
const files = @import("files.zig");
const stdx = @import("stdx.zig");

pub fn main(init: std.process.Init) !void {
    var args = std.process.Args.Iterator.init(init.minimal.args);
    _ = args.next();
    const seed = try std.fmt.parseInt(u64, args.next() orelse "1", 10);
    const steps = try std.fmt.parseInt(u32, args.next() orelse "1000", 10);
    const debug_stage = std.meta.stringToEnum(simulation.DebugStage, args.next() orelse "complete") orelse return error.InvalidDebugStage;
    if (steps > 1_000_000 or args.next() != null) return error.InvalidArguments;
    const bookmark = .{
        .schema_version = 2,
        .source_sha256 = identity.source_sha256,
        .compiler_version = builtin.zig_version_string,
        .target = @tagName(builtin.cpu.arch) ++ "-" ++ @tagName(builtin.os.tag),
        .config = simulation.model_config,
        .initial_state = "two_complete_values_v1",
        .scheduler_version = 2,
        .seed = seed,
        .event_prefix = steps,
        .debug_stage = debug_stage,
    };
    const result = simulation.run(init.gpa, seed, steps) catch |failure| {
        try emit(.{ .status = "failed", .bookmark = bookmark, .failure = @errorName(failure) });
        return error.SimulationFailed;
    };
    const debug = simulation.debug_flow(init.gpa, debug_stage) catch |failure| {
        try emit(.{ .status = "failed", .bookmark = bookmark, .failure = @errorName(failure) });
        return error.DebugScenarioFailed;
    };
    try emit(.{ .status = "passed", .bookmark = bookmark, .simulation = result, .debug = debug });
}

fn emit(value: anytype) !void {
    var output: [32768]u8 = undefined;
    const body = try stdx.json_encode(&output, value);
    try files.write_all(1, body);
    try files.write_all(1, "\n");
}
