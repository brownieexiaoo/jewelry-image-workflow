#!/usr/bin/env swift
//
// macos_cutout.swift — 用 macOS Vision 抠出前景，输出无损 RGBA PNG。
//
// 用法:
//   swift macos_cutout.swift <input_image> --out <output_directory>
//
// 输出为 <output_directory>/foreground.png；拒绝覆盖已有文件或写入安装包。
// 依赖 macOS 14+ 和 Xcode Command Line Tools；由 Python 调用时缓存位于临时目录。
//
// 流程:
//   1. ImageIO 读图（自动按 EXIF 方向摆正）。
//   2. VNGenerateForegroundInstanceMaskRequest 生成全部前景实例的蒙版。
//   3. CIBlendWithMask 把原图与全透明背景按蒙版混合。
//   4. 反预乘 alpha 后写 PNG（PNG 使用直通 alpha，避免半透明边缘发黑）。
//
// 失败时向 stderr 打印原因并以非 0 退出，便于 Python 侧 subprocess 捕获。

import Foundation
import CoreGraphics
import CoreImage
import CoreVideo
import ImageIO
import UniformTypeIdentifiers
import Vision

enum CutoutError: Error, CustomStringConvertible {
    case usage(String)
    case unavailable(String)
    case decode(String)
    case noForeground
    case maskFailed(String)
    case renderFailed
    case encodeFailed(String)

    var description: String {
        switch self {
        case .usage(let m): return m
        case .unavailable(let m): return m
        case .decode(let m): return m
        case .noForeground: return "Vision 未在图像中找到前景实例（可能整张图都是背景）"
        case .maskFailed(let m): return "生成前景蒙版失败: \(m)"
        case .renderFailed: return "CoreImage 渲染最终图像失败"
        case .encodeFailed(let m): return m
        }
    }
}

func fail(_ error: CutoutError) -> Never {
    FileHandle.standardError.write(("macos_cutout: " + error.description + "\n").data(using: .utf8)!)
    exit(1)
}

// MARK: - 输入

let arguments = CommandLine.arguments
guard arguments.count == 4, arguments[2] == "--out" else {
    fail(.usage("用法: swift macos_cutout.swift <input_image> --out <output_directory>"))
}

let inputURL = URL(fileURLWithPath: arguments[1]).standardizedFileURL
let outputDirectory = URL(fileURLWithPath: arguments[3]).standardizedFileURL.resolvingSymlinksInPath()
let outputURL = outputDirectory.appendingPathComponent("foreground.png")
let packageURL = URL(fileURLWithPath: #filePath).standardizedFileURL
    .resolvingSymlinksInPath().deletingLastPathComponent().deletingLastPathComponent()
guard outputDirectory.path != packageURL.path,
      !outputDirectory.path.hasPrefix(packageURL.path + "/") else {
    fail(.usage("--out 必须位于安装包之外"))
}
guard !FileManager.default.fileExists(atPath: outputURL.path) else {
    fail(.encodeFailed("拒绝覆盖已有输出: \(outputURL.path)"))
}

guard FileManager.default.fileExists(atPath: inputURL.path) else {
    fail(.decode("输入文件不存在: \(inputURL.path)"))
}

// MARK: - 解码（含 EXIF 方向）

func loadSourceImage(from url: URL) throws -> CGImage {
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          CGImageSourceGetCount(source) > 0 else {
        throw CutoutError.decode("无法读取图像: \(url.path)")
    }

    // 先取原始像素尺寸，作为缩略图上限，既应用 EXIF 变换又不放大。
    var maxPixelSize = 4096
    if let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any] {
        let width = (props[kCGImagePropertyPixelWidth] as? NSNumber)?.intValue ?? 0
        let height = (props[kCGImagePropertyPixelHeight] as? NSNumber)?.intValue ?? 0
        if width > 0, height > 0 {
            maxPixelSize = max(width, height)
        }
    }

    let options: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
    ]
    guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
        throw CutoutError.decode("图像解码失败: \(url.path)")
    }
    return image
}

// MARK: - 主流程

func run() throws -> (width: Int, height: Int) {
    let cgImage = try loadSourceImage(from: inputURL)
    guard cgImage.width >= 2, cgImage.height >= 2 else {
        throw CutoutError.decode("图像尺寸过小: \(cgImage.width)x\(cgImage.height)")
    }

    let extent = CGRect(x: 0, y: 0, width: cgImage.width, height: cgImage.height)
    let sRGB = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()

    guard #available(macOS 14.0, *) else {
        throw CutoutError.unavailable("VNGenerateForegroundInstanceMaskRequest 需要 macOS 14 及以上")
    }

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    let request = VNGenerateForegroundInstanceMaskRequest()
    do {
        try handler.perform([request])
    } catch {
        throw CutoutError.maskFailed(error.localizedDescription)
    }

    guard let observations = request.results, !observations.isEmpty else {
        throw CutoutError.noForeground
    }

    // 逐实例蒙版取并集（通常只有一个 observation，这里仍然做通用处理）。
    var combinedMask: CIImage?
    for observation in observations where !observation.allInstances.isEmpty {
        let buffer: CVPixelBuffer
        do {
            buffer = try observation.generateScaledMaskForImage(
                forInstances: observation.allInstances,
                from: handler
            )
        } catch {
            throw CutoutError.maskFailed(error.localizedDescription)
        }
        var mask = CIImage(cvPixelBuffer: buffer)
        // 防御：蒙版尺寸若与图像不一致，等比拉伸到图像坐标系。
        let maskExtent = mask.extent
        if maskExtent.width > 0, maskExtent.height > 0,
           abs(maskExtent.width - extent.width) > 0.5 || abs(maskExtent.height - extent.height) > 0.5 {
            mask = mask.transformed(by: CGAffineTransform(
                scaleX: extent.width / maskExtent.width,
                y: extent.height / maskExtent.height
            ))
        }
        if let existing = combinedMask {
            combinedMask = mask.applyingFilter("CIMaximumComposition", parameters: [
                kCIInputBackgroundImageKey: existing,
            ])
        } else {
            combinedMask = mask
        }
    }

    guard let mask = combinedMask else {
        throw CutoutError.noForeground
    }

    let foreground = CIImage(cgImage: cgImage).cropped(to: extent)
    let clearBackground = CIImage(color: CIColor(red: 0, green: 0, blue: 0, alpha: 0))
        .cropped(to: extent)

    // 蒙版亮部保留前景、暗部保留透明背景。
    let blended = foreground.applyingFilter("CIBlendWithMask", parameters: [
        kCIInputBackgroundImageKey: clearBackground,
        kCIInputMaskImageKey: mask,
    ])

    let context = CIContext(options: [
        .workingColorSpace: sRGB,
        .outputColorSpace: sRGB,
        .cacheIntermediates: false,
    ])

    // CI 输出是预乘 alpha，PNG 需要直通 alpha：先取出预乘像素，再逐像素反预乘。
    guard let premultiplied = context.createCGImage(blended, from: extent, format: .RGBA8, colorSpace: sRGB) else {
        throw CutoutError.renderFailed
    }

    let width = extent.width.isFinite ? Int(extent.width) : cgImage.width
    let height = extent.height.isFinite ? Int(extent.height) : cgImage.height
    let bytesPerRow = width * 4
    var pixels = [UInt8](repeating: 0, count: bytesPerRow * height)

    let drawOK: Bool = pixels.withUnsafeMutableBytes { raw -> Bool in
        guard let base = raw.baseAddress,
              let bitmap = CGContext(
                data: base,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: bytesPerRow,
                space: sRGB,
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
              ) else {
            return false
        }
        bitmap.interpolationQuality = .none
        bitmap.draw(premultiplied, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    guard drawOK else {
        throw CutoutError.renderFailed
    }

    for index in stride(from: 0, to: pixels.count, by: 4) {
        let alpha = Int(pixels[index + 3])
        if alpha == 0 {
            pixels[index] = 0
            pixels[index + 1] = 0
            pixels[index + 2] = 0
            continue
        }
        if alpha == 255 {
            continue
        }
        for channel in 0..<3 {
            let value = (Int(pixels[index + channel]) * 255 + alpha / 2) / alpha
            pixels[index + channel] = UInt8(min(255, value))
        }
    }

    guard let provider = CGDataProvider(data: Data(pixels) as CFData),
          let straightImage = CGImage(
            width: width,
            height: height,
            bitsPerComponent: 8,
            bitsPerPixel: 32,
            bytesPerRow: bytesPerRow,
            space: sRGB,
            bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.last.rawValue),
            provider: provider,
            decode: nil,
            shouldInterpolate: false,
            intent: .defaultIntent
          ) else {
        throw CutoutError.renderFailed
    }

    // MARK: - 输出

    do {
        try FileManager.default.createDirectory(
            at: outputURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
    } catch {
        throw CutoutError.encodeFailed("无法创建输出目录: \(error.localizedDescription)")
    }

    let encoded = NSMutableData()
    guard let destination = CGImageDestinationCreateWithData(
        encoded,
        UTType.png.identifier as CFString,
        1,
        nil
    ) else {
        throw CutoutError.encodeFailed("无法创建 PNG 输出: \(outputURL.path)")
    }
    let properties: [CFString: Any] = [
        kCGImagePropertyHasAlpha: true
    ]
    CGImageDestinationAddImage(destination, straightImage, properties as CFDictionary)
    guard CGImageDestinationFinalize(destination) else {
        throw CutoutError.encodeFailed("PNG 写入失败: \(outputURL.path)")
    }

    do {
        try (encoded as Data).write(to: outputURL, options: .withoutOverwriting)
    } catch {
        throw CutoutError.encodeFailed("无法写入新文件（已有文件不会覆盖）: \(error.localizedDescription)")
    }

    return (width, height)
}

do {
    let result = try run()
    print("macos_cutout: \(result.width)x\(result.height) → \(outputURL.path)")
} catch let error as CutoutError {
    fail(error)
} catch {
    fail(.maskFailed(error.localizedDescription))
}
