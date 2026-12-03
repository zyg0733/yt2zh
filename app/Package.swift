// swift-tools-version: 6.0
import PackageDescription

// The application includes the same Core sources through XcodeGen.
// This package permits real Foundation unit tests on Linux and macOS;
// it does NOT build the SwiftUI application on Linux.
let package = Package(
    name: "YT2ZHCore",
    platforms: [.macOS(.v15)],
    products: [.library(name: "YT2ZHCore", targets: ["YT2ZHCore"])],
    targets: [
        .target(name: "YT2ZHCore", path: "yt2zh/Core"),
        .testTarget(name: "YT2ZHCoreTests", dependencies: ["YT2ZHCore"], path: "Tests/YT2ZHCoreTests")
    ]
)
