import SwiftUI

/// Recording of the visit with an AI summary and the transcript.
struct MeetingAssistantView: View {
    private let lines: [(String, String, String)] = [
        ("0:04", "Sam Okafor", "Thanks for having me. Let's start with your current electricity usage."),
        ("0:12", "CODE University", "We use around 5,200 kilowatt hours a year, and the bills keep going up."),
        ("1:48", "Sam Okafor", "Your south-west roof fits about 24 modules, roughly 10.4 kWp."),
        ("2:31", "CODE University", "And the battery, is that worth it for a family of four?"),
        ("2:40", "Sam Okafor", "With 10 kWh you'd cover close to 78% of your own usage."),
    ]

    var body: some View {
        DetailScreen(title: "Meeting Assistant") {
            VStack(alignment: .leading, spacing: 0) {
                // Player
                HStack(spacing: 14) {
                    Image(systemName: "pause.fill")
                        .font(.system(size: 13))
                        .foregroundStyle(.white)
                        .frame(width: 36, height: 36)
                        .background(Color(hex: 0x4B5563), in: Circle())
                    Waveform(color: Palette.indigo.opacity(0.75), bars: 60, seed: 2)
                        .frame(height: 30)
                    Text("24:47")
                        .font(.geist(22, .medium))
                        .foregroundStyle(Palette.ink)
                }
                .padding(.horizontal, 16)
                .frame(height: 72)
                .background(Color(hex: 0xF1F3F5), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .padding(.bottom, 22)

                HStack(alignment: .center, spacing: 8) {
                    Text("Summary").font(.geist(24, .semibold)).foregroundStyle(Palette.ink)
                    Image(systemName: "sparkles")
                        .font(.system(size: 15))
                        .foregroundStyle(Color(hex: 0xE5566F))
                    Spacer()
                    Text("Show transcription")
                        .font(.geist(15, .medium))
                        .foregroundStyle(Palette.blue)
                }
                .padding(.bottom, 16)

                Text("Customer information")
                    .font(.geist(16, .semibold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 8)
                Text("CODE University, Berlin. Campus building. South-west roof, 38° pitch, approx. 62 m² usable, no shading.")
                    .font(.geist(15))
                    .lineSpacing(4)
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 20)

                Text("Discussed solutions")
                    .font(.geist(16, .semibold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 10)
                VStack(alignment: .leading, spacing: 10) {
                    solution("sun.max", Palette.amberInk, "10.4 kWp PV system, 24 modules")
                    solution("battery.75percent", Palette.green, "10 kWh battery storage, approx. 78% self-sufficiency")
                    solution("powerplug", Palette.blue, "11 kW wallbox as option, EV planned for 2027")
                }
                .padding(.bottom, 20)

                Divider().overlay(Palette.line).padding(.bottom, 20)

                Text("Transcription")
                    .font(.geist(24, .semibold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 14)
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(lines, id: \.0) { line in
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(spacing: 6) {
                                Text("[\(line.0)]").font(.geist(15)).foregroundStyle(Palette.blue)
                                Text(line.1).font(.geist(15, .semibold)).foregroundStyle(Palette.ink)
                            }
                            Text(line.2)
                                .font(.geist(15))
                                .lineSpacing(4)
                                .foregroundStyle(Palette.ink)
                        }
                    }
                }
            }
        }
    }

    private func solution(_ icon: String, _ color: Color, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: icon)
                .font(.system(size: 14, weight: .medium))
                .foregroundStyle(color)
                .frame(width: 20)
            Text(text).font(.geist(15)).foregroundStyle(Palette.ink)
        }
    }
}

#Preview { NavigationStack { MeetingAssistantView() } }
