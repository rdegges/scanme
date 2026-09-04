import Foundation

/// What the app knows about one lead on this device, reduced to what reconciliation needs.
public struct LocalLeadSnapshot: Sendable, Equatable {
    public let clientUUID: UUID
    public let serverLeadID: UUID?
    /// Server field keys the rep changed locally and has not synced yet. Those values must win
    /// over anything the server sends until the patch lands.
    public let dirtyFields: Set<LeadField>

    public init(clientUUID: UUID, serverLeadID: UUID?, dirtyFields: Set<LeadField>) {
        self.clientUUID = clientUUID
        self.serverLeadID = serverLeadID
        self.dirtyFields = dirtyFields
    }
}

public enum ReconcileAction: Sendable, Equatable {
    /// Overwrite the local record's non-dirty fields (including nulls) with the server's.
    case update(clientUUID: UUID, with: LeadOut, preserving: Set<LeadField>)
    /// A lead this device has never seen (a teammate's capture): create a synced local record.
    case create(LeadOut)
    /// A synced local record the server no longer has: delete it locally.
    case remove(clientUUID: UUID)
    /// Two local records resolve to one server lead (ingest dedup returned another rep's primary):
    /// fold the duplicate into the survivor, carrying over any unsynced edits it holds.
    case merge(duplicate: UUID, into: UUID)
}

/// Decides how a pulled lead list applies to the local store. Pure, so the rules live under the
/// package checks; the app applies the actions to SwiftData.
///
/// Rules: match by server id first, and by client uuid only for records that never synced (ingest
/// dedup can hand back another rep's primary lead with a different client uuid). Dirty fields are
/// preserved. Unsynced records are never touched. A synced record absent from the server is
/// removed ONLY when the response was complete: a failed, timed-out, or filtered pull deletes
/// nothing, because "not in this response" is not "gone".
public enum LeadReconciler {
    public static func plan(
        local: [LocalLeadSnapshot], server: [LeadOut]?, complete: Bool
    ) -> [ReconcileAction] {
        guard let server else { return [] }
        var actions: [ReconcileAction] = []

        // Locals that share a server id: keep the one with local changes (or the first), fold the
        // rest into it. Edited duplicates fold too; the app moves their edits onto the survivor.
        var byServerID: [UUID: [LocalLeadSnapshot]] = [:]
        for l in local {
            if let sid = l.serverLeadID { byServerID[sid, default: []].append(l) }
        }
        var survivors: [UUID: LocalLeadSnapshot] = [:]
        for (sid, group) in byServerID {
            let survivor = group.first { !$0.dirtyFields.isEmpty } ?? group[0]
            survivors[sid] = survivor
            for dup in group where dup.clientUUID != survivor.clientUUID {
                actions.append(.merge(duplicate: dup.clientUUID, into: survivor.clientUUID))
            }
        }
        let unsyncedByClient = Dictionary(
            uniqueKeysWithValues: local.filter { $0.serverLeadID == nil }.map { ($0.clientUUID, $0) }
        )

        var seenServerIDs: Set<UUID> = []
        for lead in server {
            seenServerIDs.insert(lead.id)
            if let l = survivors[lead.id] {
                actions.append(.update(clientUUID: l.clientUUID, with: lead, preserving: l.dirtyFields))
            } else if let l = unsyncedByClient[lead.clientUuid] {
                // Our capture landed (or dedup matched it) while we thought it was still pending.
                actions.append(.update(clientUUID: l.clientUUID, with: lead, preserving: l.dirtyFields))
            } else {
                actions.append(.create(lead))
            }
        }

        if complete {
            for (sid, l) in survivors where !seenServerIDs.contains(sid) {
                actions.append(.remove(clientUUID: l.clientUUID))
            }
        }
        return actions
    }
}
