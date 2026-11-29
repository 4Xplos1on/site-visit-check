import Foundation

/// A field of an engine answer that may be missing or arrive in an unexpected shape.
/// It becomes nil instead of failing the whole answer, so one odd field never turns
/// a checked photo into "Not checked". Use as `@Lenient var status: String?`.
@propertyWrapper
struct Lenient<Value: Decodable>: Decodable {
    var wrappedValue: Value?

    init(wrappedValue: Value?) { self.wrappedValue = wrappedValue }

    init(from decoder: Decoder) throws {
        wrappedValue = try? decoder.singleValueContainer().decode(Value.self)
    }
}

extension KeyedDecodingContainer {
    /// A missing key is nil too (the synthesized decoder would otherwise require it).
    func decode<Value>(_ type: Lenient<Value>.Type, forKey key: Key) throws -> Lenient<Value> {
        (try? decodeIfPresent(type, forKey: key)) ?? Lenient(wrappedValue: nil)
    }
}
