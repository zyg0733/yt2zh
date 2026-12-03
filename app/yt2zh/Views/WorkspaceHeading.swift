import SwiftUI

/// Shared heading for task editors, setup and library windows.
struct WorkspaceHeading: View {
    let title: String
    let symbol: String
    var detail: String? = nil

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            Image(systemName: symbol)
                .font(.system(size: 18, weight: .medium))
                .foregroundStyle(.tint)
                .frame(width: 36, height: 36)
                .background(.tint.opacity(0.1), in: RoundedRectangle(cornerRadius: 9))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.title3.weight(.semibold)).accessibilityAddTraits(.isHeader)
                if let detail { Text(detail).font(.callout).foregroundStyle(.secondary) }
            }
        }
    }
}
