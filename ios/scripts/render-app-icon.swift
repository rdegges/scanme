#!/usr/bin/env swift
// Reproducible, original vector-drawn app icon. No external fonts or image dependencies.
// Run from ios/: swift scripts/render-app-icon.swift
import AppKit

let output = URL(fileURLWithPath: "App/Assets.xcassets/AppIcon.appiconset/icon-1024.png")
let context = CGContext(
    data: nil, width: 1024, height: 1024, bitsPerComponent: 8, bytesPerRow: 4096,
    space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(cgContext: context, flipped: false)
context.setShouldAntialias(true)
let ink = NSColor(srgbRed: 0.035, green: 0.090, blue: 0.125, alpha: 1)
let teal = NSColor(srgbRed: 0.169, green: 0.890, blue: 0.812, alpha: 1)
ink.setFill()
NSBezierPath(rect: NSRect(x: 0, y: 0, width: 1024, height: 1024)).fill()

// Four open corners remain legible at home-screen size. iOS supplies the outer icon mask.
teal.setStroke()
for (x, y, dx, dy) in [(196.0, 196.0, 1.0, 1.0), (828, 196, -1, 1),
                        (196, 828, 1, -1), (828, 828, -1, -1)] {
    let corner = NSBezierPath()
    corner.move(to: NSPoint(x: x, y: y + dy * 134))
    corner.line(to: NSPoint(x: x, y: y))
    corner.line(to: NSPoint(x: x + dx * 134, y: y))
    corner.lineWidth = 44
    corner.lineCapStyle = .round
    corner.lineJoinStyle = .round
    corner.stroke()
}

NSColor.white.setFill()
NSBezierPath(roundedRect: NSRect(x: 320, y: 258, width: 384, height: 508),
             xRadius: 44, yRadius: 44).fill()
ink.setFill()
NSBezierPath(ovalIn: NSRect(x: 456, y: 565, width: 112, height: 112)).fill()
NSBezierPath(roundedRect: NSRect(x: 414, y: 448, width: 196, height: 90),
             xRadius: 45, yRadius: 45).fill()
teal.setFill()
NSBezierPath(roundedRect: NSRect(x: 397, y: 361, width: 230, height: 28),
             xRadius: 14, yRadius: 14).fill()
NSGraphicsContext.restoreGraphicsState()
let bitmap = NSBitmapImageRep(cgImage: context.makeImage()!)
try bitmap.representation(using: .png, properties: [:])!.write(to: output, options: .atomic)
print("Rendered opaque 1024px app icon: \(output.path)")
