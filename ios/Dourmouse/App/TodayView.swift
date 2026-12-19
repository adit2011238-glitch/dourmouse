import SwiftUI
import DourmouseKit

struct TodayView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        NavigationStack {
            List {
                if let board = model.today {
                    if let greeting = board.greeting, let date = greeting.date {
                        Section { Text(date).foregroundStyle(.secondary) }
                    }
                    if !board.needsYou.isEmpty {
                        Section("Needs you") {
                            ForEach(board.needsYou) { item in
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(item.title)
                                    if let note = item.note, !note.isEmpty { Text(note).font(.footnote).foregroundStyle(.secondary) }
                                }
                            }
                        }
                    }
                    if !board.strip.isEmpty {
                        Section("Today") {
                            ForEach(board.strip) { card in
                                HStack {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(card.title)
                                        if let line = card.line, !line.isEmpty { Text(line).font(.footnote).foregroundStyle(.secondary) }
                                    }
                                    Spacer()
                                    if let number = card.number { Text(Self.format(number)).font(.title3.weight(.semibold)).monospacedDigit() }
                                }
                            }
                        }
                    }
                    if let agents = board.office?.agents, !agents.isEmpty {
                        Section("Agents") {
                            ForEach(agents) { agent in
                                HStack {
                                    Text(agent.name)
                                    Spacer()
                                    Text(agent.status ?? "").foregroundStyle(agent.status == "working" ? Color.green : .secondary)
                                }
                            }
                        }
                    }
                } else {
                    Section { ProgressView() }
                }
            }
            .groupedList()
            .navigationTitle(model.today?.greeting?.part.map { "Good \($0)" } ?? "Today")
            .refreshable { await model.refreshToday() }
            .safeAreaInset(edge: .bottom) {
                StopButton().padding(.horizontal).padding(.top, 8).padding(.bottom, 4).background(.bar)
            }
        }
    }

    static func format(_ number: Double) -> String {
        number.rounded() == number ? String(Int(number)) : String(format: "%.1f", number)
    }
}
