import Foundation

/// The lead list's filter chips. `mine` is what this rep captured, including leads not yet
/// synced, which carry no server attribution.
public enum LeadFilter: String, CaseIterable, Sendable, Identifiable {
    case all, mine, needsReview, hot

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .all: "All"
        case .mine: "Mine"
        case .needsReview: "Needs review"
        case .hot: "Hot"
        }
    }
}

/// What filtering and search need to know about one lead, independent of how the app stores it.
public struct LeadListItem: Sendable {
    public var firstName: String?
    public var lastName: String?
    public var company: String?
    public var jobTitle: String?
    public var email: String?
    public var capturedBy: UUID?
    public var needsReview: Bool
    public var hotFlag: Bool

    public init(
        firstName: String? = nil, lastName: String? = nil, company: String? = nil, jobTitle: String? = nil,
        email: String? = nil, capturedBy: UUID? = nil, needsReview: Bool = false, hotFlag: Bool = false
    ) {
        self.firstName = firstName
        self.lastName = lastName
        self.company = company
        self.jobTitle = jobTitle
        self.email = email
        self.capturedBy = capturedBy
        self.needsReview = needsReview
        self.hotFlag = hotFlag
    }
}

/// Pure rules behind the lead list: which leads a filter keeps, what a search matches, and how a
/// shared lead's attribution reads from this rep's point of view.
public enum LeadListRules {
    public static func matches(_ item: LeadListItem, filter: LeadFilter, me: UUID?) -> Bool {
        switch filter {
        case .all: true
        case .mine: item.capturedBy == nil || item.capturedBy == me
        case .needsReview: item.needsReview
        case .hot: item.hotFlag
        }
    }

    /// Every whitespace-separated term must appear in the name, company, job title, or email.
    /// Case, accents, and character width do not matter ("jose" finds "José", "ACME" finds "ＡＣＭＥ").
    public static func matches(_ item: LeadListItem, search: String) -> Bool {
        SearchQuery(search).matches(item)
    }

    /// A search split into terms once, so a list of hundreds of rows does not re-tokenize the query
    /// for every row on every keystroke.
    public struct SearchQuery: Sendable {
        private let terms: [String]

        public init(_ text: String) {
            terms = text.split(whereSeparator: \.isWhitespace).map(String.init)
        }

        public var isEmpty: Bool { terms.isEmpty }

        public func matches(_ item: LeadListItem) -> Bool {
            guard !terms.isEmpty else { return true }
            let haystack = [item.firstName, item.lastName, item.company, item.jobTitle, item.email]
                .compactMap { $0 }
                .joined(separator: " ")
            return terms.allSatisfy {
                haystack.range(of: $0, options: [.caseInsensitive, .diacriticInsensitive, .widthInsensitive]) != nil
            }
        }
    }

    /// Who else touched a lead. Nil for a lead this rep captured and nobody else edited: that is
    /// the common case, and labeling it would be noise. A teammate whose name the server did not
    /// send is still "a teammate", never a blank.
    public static func attribution(
        capturedBy: UUID?, capturedByName: String?, updatedBy: UUID?, updatedByName: String?, me: UUID?
    ) -> String? {
        func who(_ id: UUID, _ name: String?) -> String {
            if id == me { return "you" }
            if let name = name?.trimmingCharacters(in: .whitespaces), !name.isEmpty { return name }
            return "a teammate"
        }
        let mine = capturedBy == nil || capturedBy == me
        let editor = updatedBy.flatMap { $0 != capturedBy ? who($0, updatedByName) : nil }
        switch (mine, capturedBy, editor) {
        case (true, _, nil): return nil
        case (true, _, let editor?): return "Edited by \(editor)"
        case (false, let capturer?, nil): return "Captured by \(who(capturer, capturedByName))"
        case (false, let capturer?, let editor?): return "Captured by \(who(capturer, capturedByName)) · edited by \(editor)"
        case (false, nil, _): return nil  // unreachable: `mine` is true when capturedBy is nil
        }
    }
}
