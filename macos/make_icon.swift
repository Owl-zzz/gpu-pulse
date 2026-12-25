import AppKit
import CoreGraphics
import Foundation

// Generates a crisp 1024x1024 macOS app icon PNG for GPU Pulse.

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: make_icon.swift <output.png>\n", stderr)
    exit(1)
}

let outPath = CommandLine.arguments[1]
let size = 1024
let rect = CGRect(x: 0, y: 0, width: size, height: size)

guard let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: size,
    pixelsHigh: size,
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
) else {
    fputs("Failed to allocate bitmap\n", stderr)
    exit(1)
}

NSGraphicsContext.saveGraphicsState()
let nsCtx = NSGraphicsContext(bitmapImageRep: rep)!
NSGraphicsContext.current = nsCtx
let ctx = nsCtx.cgContext

// Rounded squircle background
let inset: CGFloat = 68
let cardRect = rect.insetBy(dx: inset, dy: inset)
let bgPath = CGPath(roundedRect: cardRect, cornerWidth: 205, cornerHeight: 205, transform: nil)
ctx.saveGState()
ctx.addPath(bgPath)
ctx.clip()

let cs = CGColorSpaceCreateDeviceRGB()
let bgGrad = CGGradient(
    colorsSpace: cs,
    colors: [
        CGColor(red: 0.05, green: 0.09, blue: 0.17, alpha: 1.0),
        CGColor(red: 0.08, green: 0.14, blue: 0.27, alpha: 1.0),
        CGColor(red: 0.05, green: 0.07, blue: 0.14, alpha: 1.0),
    ] as CFArray,
    locations: [0.0, 0.52, 1.0]
)!
ctx.drawLinearGradient(
    bgGrad,
    start: CGPoint(x: inset, y: CGFloat(size) - inset),
    end: CGPoint(x: CGFloat(size) - inset, y: inset),
    options: []
)

// Subtle radial glow
let glow = CGGradient(
    colorsSpace: cs,
    colors: [
        CGColor(red: 0.13, green: 0.83, blue: 0.93, alpha: 0.30),
        CGColor(red: 0.55, green: 0.36, blue: 0.96, alpha: 0.12),
        CGColor(red: 0.0, green: 0.0, blue: 0.0, alpha: 0.0),
    ] as CFArray,
    locations: [0.0, 0.45, 1.0]
)!
ctx.drawRadialGradient(
    glow,
    startCenter: CGPoint(x: 420, y: 600),
    startRadius: 20,
    endCenter: CGPoint(x: 512, y: 512),
    endRadius: 460,
    options: []
)
ctx.restoreGState()

// Crisp outer border
ctx.addPath(bgPath)
ctx.setStrokeColor(CGColor(red: 0.22, green: 0.78, blue: 0.95, alpha: 0.42))
ctx.setLineWidth(8)
ctx.strokePath()

// GPU Board Frame
let gpuRect = CGRect(x: 200, y: 310, width: 624, height: 390)
let gpuPath = CGPath(roundedRect: gpuRect, cornerWidth: 44, cornerHeight: 44, transform: nil)
ctx.addPath(gpuPath)
ctx.setFillColor(CGColor(red: 0.07, green: 0.11, blue: 0.20, alpha: 0.92))
ctx.fillPath()
ctx.addPath(gpuPath)
ctx.setStrokeColor(CGColor(red: 0.13, green: 0.83, blue: 0.93, alpha: 0.95))
ctx.setLineWidth(18)
ctx.strokePath()

// Fan Ring on Left
let fanCenter = CGPoint(x: 382, y: 505)
ctx.setStrokeColor(CGColor(red: 0.13, green: 0.83, blue: 0.93, alpha: 0.95))
ctx.setLineWidth(18)
ctx.addArc(center: fanCenter, radius: 108, startAngle: 0, endAngle: .pi * 2, clockwise: false)
ctx.strokePath()

ctx.setFillColor(CGColor(red: 0.65, green: 0.55, blue: 0.98, alpha: 0.95))
ctx.addArc(center: fanCenter, radius: 34, startAngle: 0, endAngle: .pi * 2, clockwise: false)
ctx.fillPath()

// Telemetry Bars on Right
let barColors: [CGColor] = [
    CGColor(red: 0.06, green: 0.73, blue: 0.51, alpha: 1.0),
    CGColor(red: 0.13, green: 0.83, blue: 0.93, alpha: 1.0),
    CGColor(red: 0.65, green: 0.55, blue: 0.98, alpha: 1.0),
]
let barWidths: [CGFloat] = [210, 170, 130]
for i in 0..<3 {
    let y = CGFloat(575 - i * 80)
    let track = CGPath(roundedRect: CGRect(x: 545, y: y, width: 220, height: 28), cornerWidth: 14, cornerHeight: 14, transform: nil)
    ctx.addPath(track)
    ctx.setFillColor(CGColor(red: 0.58, green: 0.64, blue: 0.72, alpha: 0.22))
    ctx.fillPath()

    let fill = CGPath(roundedRect: CGRect(x: 545, y: y, width: barWidths[i], height: 28), cornerWidth: 14, cornerHeight: 14, transform: nil)
    ctx.addPath(fill)
    ctx.setFillColor(barColors[i])
    ctx.fillPath()
}

// PCIe Connector Gold Pins at Bottom
let pinRect = CGPath(roundedRect: CGRect(x: 300, y: 264, width: 320, height: 34), cornerWidth: 10, cornerHeight: 10, transform: nil)
ctx.addPath(pinRect)
ctx.setFillColor(CGColor(red: 0.96, green: 0.62, blue: 0.04, alpha: 0.9))
ctx.fillPath()

// Pulse Wave Line across top
ctx.beginPath()
ctx.move(to: CGPoint(x: 240, y: 780))
ctx.addLine(to: CGPoint(x: 390, y: 780))
ctx.addLine(to: CGPoint(x: 440, y: 840))
ctx.addLine(to: CGPoint(x: 495, y: 725))
ctx.addLine(to: CGPoint(x: 550, y: 825))
ctx.addLine(to: CGPoint(x: 595, y: 780))
ctx.addLine(to: CGPoint(x: 784, y: 780))
ctx.setStrokeColor(CGColor(red: 0.06, green: 0.73, blue: 0.51, alpha: 0.95))
ctx.setLineWidth(18)
ctx.setLineCap(.round)
ctx.setLineJoin(.round)
ctx.strokePath()

NSGraphicsContext.restoreGraphicsState()

guard let pngData = rep.representation(using: .png, properties: [:]) else {
    fputs("Failed to encode PNG\n", stderr)
    exit(1)
}
try pngData.write(to: URL(fileURLWithPath: outPath))
