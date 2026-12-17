// swift-tools-version:5.9
import PackageDescription

// Everything the iPhone app needs to talk to the Dourmouse Mac server, with no UI in it so it builds and tests
// on a Mac with `swift test`.
let package = Package(
    name: "DourmouseKit",
    platforms: [.iOS(.v17), .macOS(.v14)],
    products: [.library(name: "DourmouseKit", targets: ["DourmouseKit"])],
    targets: [
        .target(name: "DourmouseKit"),
        .testTarget(name: "DourmouseKitTests", dependencies: ["DourmouseKit"]),
    ]
)
