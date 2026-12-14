// swift-tools-version:6.2
import PackageDescription

let package = Package(
    name: "TubesSpike",
    platforms: [.iOS(.v26), .macOS(.v26)],
    products: [
        .library(name: "TubesSpike", targets: ["TubesSpike"])
    ],
    dependencies: [
        .package(path: "../../Packages/PQRCCore"),
        .package(path: "../../Packages/PQRCNostr"),
        .package(url: "https://github.com/apple/swift-crypto.git", exact: "4.5.0"),
        .package(url: "https://github.com/21-DOT-DEV/swift-secp256k1", exact: "0.23.2"),
    ],
    targets: [
        .target(
            name: "TubesSpike",
            dependencies: [
                .product(name: "PQRCCore", package: "PQRCCore"),
                .product(name: "PQRCNostr", package: "PQRCNostr"),
                .product(name: "Crypto", package: "swift-crypto"),
                .product(name: "P256K", package: "swift-secp256k1"),
            ],
            swiftSettings: [.swiftLanguageMode(.v6)]
        ),
        .testTarget(
            name: "TubesSpikeTests",
            dependencies: [
                "TubesSpike",
                .product(name: "PQRCCore", package: "PQRCCore"),
                .product(name: "PQRCNostr", package: "PQRCNostr"),
                .product(name: "Crypto", package: "swift-crypto"),
            ],
            swiftSettings: [.swiftLanguageMode(.v6)]
        ),
    ]
)
