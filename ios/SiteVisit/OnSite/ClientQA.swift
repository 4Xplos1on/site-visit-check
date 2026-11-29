import CoreGraphics
import UIKit

// On-phone image quality pre-check ported directly from reonic/web/client_qa.js
// (calibrated aspect_256 thresholds: mean_lum < 58, glare_ratio > 0.12 at Y > 245, lap_var < 250).
// Runs locally right at shutter time (<15 ms) for instant feedback while the engine checks the photo.

struct ClientQAResult {
    let meanLum: Double
    let glareRatio: Double
    let lapVar: Double
    let width: Int
    let height: Int
    let warnings: [String]

    var payload: [String: Any] {
        [
            "mean_lum": Int(meanLum.rounded()),
            "glare_ratio": (glareRatio * 10_000).rounded() / 10_000,
            "lap_var": Int(lapVar.rounded()),
            "width": width,
            "height": height,
            "warnings": warnings,
        ]
    }

    /// Short plain-language hint shown immediately while the engine check runs.
    var hintLine: String? {
        if warnings.contains("too_dark") {
            return "Looks quite dark. Turn on a light or flash if details aren't clear."
        }
        if warnings.contains("glare_blowout") {
            return "Strong glare detected. Try shooting from a slight angle if labels wash out."
        }
        if warnings.contains("possible_blur") {
            return "Looks slightly soft. Hold steady if small text needs to be read."
        }
        return nil
    }

    static func label(for warning: String) -> String {
        switch warning {
        case "too_dark": return "Too dark"
        case "glare_blowout": return "Glare"
        case "possible_blur": return "Soft focus"
        default: return warning.replacingOccurrences(of: "_", with: " ")
        }
    }
}

enum ClientQA {
    static let glarePixelThreshold: Double = 245.0
    static let meanLumMin: Double = 58.0
    static let glareRatioMax: Double = 0.12
    static let lapVarMin: Double = 250.0
    static let maxSide: Int = 256

    /// Preserve aspect ratio with longest side <= 256 px (matches client_qa.js aspect_256).
    static func targetSize(srcW: Int, srcH: Int, maxSide: Int = ClientQA.maxSide) -> (width: Int, height: Int) {
        let w = max(1, srcW)
        let h = max(1, srcH)
        let longest = max(w, h)
        if longest <= maxSide {
            return (max(3, w), max(3, h))
        }
        let scale = Double(maxSide) / Double(longest)
        return (
            max(3, Int((Double(w) * scale).rounded())),
            max(3, Int((Double(h) * scale).rounded()))
        )
    }

    /// Pure RGBA pixel metrics matching client_qa.js measure() in IEEE-754 Double precision.
    static func measure(rgba: [UInt8], width: Int, height: Int) -> (meanLum: Double, glareRatio: Double, lapVar: Double) {
        let nPx = width * height
        guard width > 0, height > 0, rgba.count >= nPx * 4 else {
            return (0, 0, 0)
        }
        var lum = [Double](repeating: 0, count: nPx)
        var sum: Double = 0
        var bright = 0
        for j in 0..<nPx {
            let i = j * 4
            let y = 0.299 * Double(rgba[i]) + 0.587 * Double(rgba[i + 1]) + 0.114 * Double(rgba[i + 2])
            lum[j] = y
            sum += y
            if y > glarePixelThreshold {
                bright += 1
            }
        }
        let meanLum = sum / Double(nPx)
        let glareRatio = Double(bright) / Double(nPx)

        var lapSum: Double = 0
        var lapSq: Double = 0
        var nLap = 0
        if width >= 3 && height >= 3 {
            for r in 1..<(height - 1) {
                let rowOff = r * width
                for col in 1..<(width - 1) {
                    let idx = rowOff + col
                    let lap = -4.0 * lum[idx] + lum[idx - 1] + lum[idx + 1] + lum[idx - width] + lum[idx + width]
                    lapSum += lap
                    lapSq += lap * lap
                    nLap += 1
                }
            }
        }
        let lapMean = nLap > 0 ? lapSum / Double(nLap) : 0.0
        let rawVar = nLap > 0 ? (lapSq / Double(nLap)) - (lapMean * lapMean) : 0.0
        let lapVar = rawVar > 0 ? rawVar : 0.0
        return (meanLum, glareRatio, lapVar)
    }

    static func warn(meanLum: Double, glareRatio: Double, lapVar: Double) -> [String] {
        var out: [String] = []
        if meanLum < meanLumMin { out.append("too_dark") }
        if glareRatio > glareRatioMax { out.append("glare_blowout") }
        if lapVar < lapVarMin { out.append("possible_blur") }
        return out
    }

    static func evaluate(_ image: UIImage) -> ClientQAResult? {
        guard let cgImage = image.cgImage else { return nil }
        let sz = targetSize(srcW: cgImage.width, srcH: cgImage.height)
        let bytesPerRow = sz.width * 4
        var buffer = [UInt8](repeating: 0, count: bytesPerRow * sz.height)
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGImageAlphaInfo.noneSkipLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        guard let ctx = CGContext(
            data: &buffer,
            width: sz.width,
            height: sz.height,
            bitsPerComponent: 8,
            bytesPerRow: bytesPerRow,
            space: colorSpace,
            bitmapInfo: bitmapInfo
        ) else {
            return nil
        }
        ctx.interpolationQuality = .medium
        ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: sz.width, height: sz.height))
        let m = measure(rgba: buffer, width: sz.width, height: sz.height)
        let warnings = warn(meanLum: m.meanLum, glareRatio: m.glareRatio, lapVar: m.lapVar)
        return ClientQAResult(
            meanLum: m.meanLum,
            glareRatio: m.glareRatio,
            lapVar: m.lapVar,
            width: sz.width,
            height: sz.height,
            warnings: warnings
        )
    }
}
