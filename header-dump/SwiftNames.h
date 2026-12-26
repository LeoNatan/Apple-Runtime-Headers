// Names and types of what Swift declares, as Swift writes them. Included by main.mm.

// From libswiftDemangle, which is part of Xcode's toolchain
extern "C" size_t swift_demangle_getDemangledName(const char *mangledName, char *buffer, size_t length);

static string demangle(const string &mangled) {
	size_t length = swift_demangle_getDemangledName(mangled.c_str(), nullptr, 0);
	string rv(length + 1, 0);
	swift_demangle_getDemangledName(mangled.c_str(), rv.data(), rv.size());
	rv.resize(strlen(rv.c_str()));
	return rv;
}

static bool isNameCharacter(char c) { return isalnum((unsigned char)c) || c == '_' || c == '$' || (c & 0x80); }

static void removeAll(string &s, const string &prefix) {
	for (size_t p = 0; (p = s.find(prefix, p)) != string::npos; ) {
		if (p == 0 || (isNameCharacter(s[p - 1]) == false && s[p - 1] != '.')) { s.erase(p, prefix.size()); } else { p++; }
	}
}

// Classes and protocols are declared with the name they have in Swift, and the attribute objc_runtime_name ties them to the mangled one
struct SwiftNames {
	struct Name { string identifier, file; }; // Module_Class and Module.Class

	static bool isMangled(const string &name) { return name.compare(0, 3, "_Tt") == 0; }

	// Different private types of a module can share a name, in which case they keep a part of what tells them apart
	void add(const string &runtimeName) {
		if (isMangled(runtimeName)) { users[make(runtimeName).identifier].insert(runtimeName); } else { users[runtimeName].insert(runtimeName); }
	}

	Name operator()(const string &runtimeName) const {
		if (isMangled(runtimeName) == false) { return {runtimeName, runtimeName}; }
		Name name = make(runtimeName);
		auto it = users.find(name.identifier);
		if (it != users.end() && it->second.size() > 1 && it->second.count(runtimeName)) {
			string suffix = "_" + sha1Suffix(runtimeName);
			name.identifier += suffix;
			name.file += suffix;
		}
		return name;
	}

private:
	std::unordered_map<string, std::set<string>> users;

	static Name make(const string &runtimeName) {
		string name = demangle(runtimeName);
		if (name.empty() || name == runtimeName) { return {runtimeName, runtimeName}; }
		name = simplified(name);
		string identifier = name;
		for (char &c : identifier) { if (isNameCharacter(c) == false) { c = '_'; } }
		return {identifier, name};
	}

	static string simplified(string name) {
		// (Name in _0123456789ABCDEF)
		for (size_t in; (in = name.find(" in _")) != string::npos; ) {
			size_t open = name.rfind('(', in), close = name.find(')', in);
			if (open == string::npos || close == string::npos) { break; }
			name = name.substr(0, open) + name.substr(open + 1, in - open - 1) + name.substr(close + 1);
		}
		// Name #1 in Module.function(argument: Type) -> Type
		size_t local = name.find(" #");
		size_t in = local == string::npos ? string::npos : name.find(" in ", local);
		if (in != string::npos) {
			string number = name.substr(local + 2, in - local - 2), context = simplified(name.substr(in + 4)), type = name.substr(0, local);
			if (context.compare(0, 7, "static ") == 0) { context.erase(0, 7); }
			size_t end = 0;
			while (end < context.size() && (isNameCharacter(context[end]) || context[end] == '.')) { end++; }
			size_t rest = number.find_first_not_of("0123456789"); // Name #1.Nested in ...
			string nested = rest == string::npos ? "" : number.substr(rest);
			return context.substr(0, end) + "." + type + (atoi(number.c_str()) > 1 ? "_" + std::to_string(atoi(number.c_str())) : "") + nested;
		}
		// (extension in Module):OtherModule.Type.Name
		const string extension = "(extension in ";
		for (size_t p; (p = name.find(extension)) != string::npos; ) {
			size_t close = name.find("):", p);
			if (close == string::npos) { break; }
			string module = name.substr(p + extension.size(), close - p - extension.size()), rest = name.substr(close + 2);
			if (rest.compare(0, 4, "__C.") == 0) { rest = module + rest.substr(3); }
			name = name.substr(0, p) + rest;
		}
		return name;
	}
};

struct SwiftField {
	string type; // As Swift writes it, or empty if it cannot be told
	string encoding; // Only of single references to an object
	bool isVariable = false;
};

using SwiftClassNames = std::unordered_map<uint64_t, string>; // Runtime names by type descriptor

// The names that Swift classes have at run time, as references to them only lead to their descriptor
static void collectSwiftClassNames(const Image &image, SwiftClassNames &out) {
	const AddressSpace &space = *image.space;
	auto it = image.sections.find("__objc_classlist");
	if (it == image.sections.end()) { return; }
	for (const Section &s : it->second) {
		for (uint64_t off = 0; off + 8 <= s.size; off += 8) {
			uint64_t cls = space.pointer(s.addr + off), data = cls ? space.pointer(cls + 32) : 0;
			if ((data & 3) == 0) { continue; }
			uint64_t descriptor = space.pointer(cls + 64);
			string name = space.string_(space.pointer((data & 0x00007FFFFFFFFFF8ULL) + 24));
			if (descriptor && name.empty() == false) { out[descriptor] = name; }
		}
	}
}

class SwiftFields {
	const AddressSpace &space;
	const SwiftClassNames &classNames;

	enum ContextKind : uint32_t { Module = 0, Extension = 1, Anonymous = 2, Protocol = 3, Class = 16, Struct = 17, Enum = 18 };

	uint64_t relative(uint64_t address) const {
		int32_t offset;
		return space.read(address, offset) && offset ? address + (int64_t)offset : 0;
	}

	// Mangled names refer to types by the location of their descriptor, which no demangler can follow in a file. This writes such names
	// out in full. As they also refer back to what they have already mentioned by its position, all positions have to be adjusted.
	struct Expansion {
		const SwiftFields &fields;
		string text;
		int substitutions = 0;
		// What the name starts with
		uint32_t kind = 0;
		uint64_t descriptor = 0;
		size_t end = 0;

		struct Source { vector<int> substitutions; vector<string> words; };

		void identifier(const string &name) { text += std::to_string(name.size()) + name; substitutions++; }

		// Writes the full name of a type and returns whether it could
		bool context(uint64_t address, int depth) {
			uint32_t flags;
			if (address == 0 || depth > 12 || fields.space.read(address, flags) == false) { return false; }
			uint32_t kind = flags & 0x1f;
			if (kind == Module) {
				string name = fields.space.string_(fields.relative(address + 8));
				if (name.empty()) { return false; }
				if (name == "Swift") { text += "s"; } else if (name == "__C" || name == "__ObjC") { text += "So"; } else { identifier(name); }
				return true;
			}
			if (kind == Extension) {
				Expansion extended{fields, text, substitutions};
				if (extended.expand(fields.relative(address + 8), depth + 1) && strchr("CVO", extended.text.back())) {
					text = extended.text;
					substitutions = extended.substitutions;
					return true;
				}
			}
			if (kind == Extension || kind == Anonymous) { return parent(address + 4, depth + 1); }
			const char *suffix = kind == Class ? "C" : kind == Struct ? "V" : kind == Enum ? "O" : kind == Protocol ? "P" : nullptr;
			string name = fields.space.string_(fields.relative(address + 8));
			if (kind >= Class && (flags >> 16 & 4)) { // Imported from C, where it can have another name that follows as N<name>
				string imported = fields.space.string_(fields.relative(address + 8) + name.size() + 1);
				if (imported.size() > 1 && imported[0] == 'N') { name = imported.substr(1); }
			}
			if (suffix == nullptr || name.empty() || parent(address + 4, depth + 1) == false) { return false; }
			identifier(name);
			text += suffix;
			substitutions++;
			return true;
		}

		bool parent(uint64_t address, int depth) {
			int32_t offset;
			if (fields.space.read(address, offset) == false || offset == 0) { return false; }
			uint64_t target = address + (int64_t)(offset & ~1);
			return (offset & 1) ? indirect(target, depth) : context(target, depth);
		}

		// Other binaries are only known by the symbols that they are expected to export
		bool indirect(uint64_t slot, int depth) {
			Pointer pointer;
			if (fields.space.readPointer(slot, pointer) == false) { return false; }
			if (pointer.bind == nullptr) { return context(pointer.value, depth); }
			const string &symbol = pointer.bind->symbol;
			if (symbol.size() < 6 || symbol.compare(0, 3, "_$s") != 0) { return false; }
			string suffix = symbol.substr(symbol.size() - 2), name = symbol.substr(3, symbol.size() - 5);
			if (suffix == "Mp") { name += "P"; } else if (suffix != "Mn") { return false; }
			return expand((const uint8_t *)name.data(), (const uint8_t *)name.data() + name.size(), 0, depth + 1);
		}

		bool expand(uint64_t address, int depth) {
			const Region *region = address ? fields.space.regionFor(address) : nullptr;
			if (region == nullptr) { return false; }
			const uint8_t *start = region->bytes + (address - region->addr);
			return expand(start, region->bytes + region->size, address, depth);
		}

		// Reads up to a zero byte or the end. address is where start is, as symbolic references are relative to themselves.
		bool expand(const uint8_t *start, const uint8_t *limit, uint64_t address, int depth) {
			Source source;
			const uint8_t *p = start;
			if (depth > 12) { return false; }
			auto peek = [&]() -> uint8_t { return p < limit ? *p : 0; };
			auto natural = [&] { int n = 0; while (isdigit(peek()) && n < 1000000) { n = n * 10 + (*p++ - '0'); } return n; };
			auto copy = [&](int n) { while (n-- > 0 && peek()) { text += (char)*p++; } };
			auto copyIndex = [&] { while (isdigit(peek())) { copy(1); } if (peek() == '_') { copy(1); } };
			auto added = [&] { source.substitutions.push_back(substitutions++); };
			auto substitute = [&](int index, int count) {
				if (index < 0 || (size_t)index >= source.substitutions.size() || count > 2048) { return false; }
				int n = source.substitutions[index];
				for (; count > 0; count--) { text += n < 26 ? string("A") + (char)('A' + n) : n == 26 ? "A_" : "A" + std::to_string(n - 27) + "_"; }
				return true;
			};

			while (uint8_t c = peek()) {
				if (text.size() > 20000) { return false; }
				if (c == 1 || c == 2) {
					if (address == 0 || limit - p < 5) { return false; }
					uint64_t target = fields.relative(address + (p - start) + 1);
					bool first = text.empty();
					if ((c == 1 ? context(target, depth + 1) : indirect(target, depth + 1)) == false) { return false; }
					source.substitutions.push_back(substitutions - 1);
					if (first) {
						char last = text.back();
						kind = last == 'C' ? Class : last == 'P' ? Protocol : Struct;
						descriptor = c == 1 ? target : fields.space.pointer(target);
						end = text.size();
					}
					p += 5;
				} else if (c == 0x0c) { // An Objective-C protocol, or one that is available as such
					if (address == 0 || limit - p < 5) { return false; }
					uint64_t target = fields.relative(address + (p - start) + 1);
					if (target == 0 || expand(fields.relative(target + 4), depth + 1) == false || hasSuffix(text, "_p") == false) { return false; }
					text.resize(text.size() - 2);
					if (text.back() != 'P') { text += "P"; substitutions++; }
					source.substitutions.push_back(substitutions - 1);
					p += 5;
				} else if (c < 0x20 || c >= 0x80) {
					return false;
				} else if (isdigit(c)) {
					if (c == '0' && p + 1 < limit && p[1] == '0') { // Punycode
						copy(2);
						string length;
						while (isdigit(peek())) { length += (char)*p; copy(1); }
						if (peek() == '_') { copy(1); }
						copy(atoi(length.c_str()));
						added();
						continue;
					}
					string name;
					bool hasWords = c == '0';
					if (hasWords) { p++; }
					do {
						while (hasWords && isalpha(peek())) {
							uint8_t word = *p++;
							if (isupper(word)) { hasWords = false; }
							size_t index = (size_t)(tolower(word) - 'a');
							if (index >= source.words.size()) { return false; }
							name += source.words[index];
						}
						if (peek() == '0') { p++; break; }
						int length = natural();
						if (length <= 0 || length > limit - p) { return false; }
						string part((const char *)p, (size_t)length);
						p += length;
						name += part;
						int wordStart = -1;
						for (int i = 0; i <= length; i++) {
							char ch = i < length ? part[i] : 0;
							if (wordStart >= 0 && (ch == '_' || ch == 0 || (isupper(part[i - 1]) == 0 && isupper(ch)))) {
								if (i - wordStart >= 2 && source.words.size() < 26) { source.words.push_back(part.substr(wordStart, i - wordStart)); }
								wordStart = -1;
							}
							if (wordStart < 0 && isdigit(ch) == 0 && ch != '_' && ch != 0) { wordStart = i; }
						}
					} while (hasWords);
					identifier(name);
					source.substitutions.push_back(substitutions - 1);
				} else if (c == 'A') {
					p++;
					for (int count = -1; ; ) {
						uint8_t s = peek();
						if (s == 0) { return false; }
						if (isdigit(s)) { count = natural(); continue; }
						p++;
						if (s == '_') { if (substitute(count + 27, 1) == false) { return false; } break; }
						if (isalpha(s) == 0 || substitute(tolower(s) - 'a', std::max(count, 1)) == false) { return false; }
						if (isupper(s)) { break; }
						count = -1;
					}
				} else if (strchr("CVOPaG", c)) {
					copy(1);
					added();
				} else if (c == 'S') {
					copy(1);
					if (peek() == 'g') { copy(1); added(); continue; }
					while (isdigit(peek())) { copy(1); }
					copy(peek() == 'c' ? 2 : 1);
				} else if (c == 'Q') {
					copy(1);
					uint8_t s = peek();
					if (s == 0 || strchr("axXyYzZ", s) == nullptr) { return false; }
					copy(1);
					if (s == 'y' || s == 'Y') { if (peek() == 'd') { copy(1); copyIndex(); } copyIndex(); }
					added();
				} else if (c == 'q') {
					copy(1);
					if (peek() == 'd') { copy(1); copyIndex(); }
					if (peek() == 'z') { copy(1); } else { copyIndex(); }
				} else if (c == 'B') {
					copy(1);
					bool sized = peek() && strchr("fiIv", peek());
					copy(1);
					if (sized) { copyIndex(); }
				} else if (c == 'X') {
					copy(1);
					bool metatype = peek() == 'm' || peek() == 'M';
					copy(metatype ? 2 : 1);
				} else if (c == 'Y') {
					copy(1);
					copy(peek() == 'j' ? 2 : 1);
				} else if (c == 'L') {
					copy(1);
					if (peek() == 'L') { copy(1); } else { copyIndex(); }
				} else if (strchr("_tcmxyzndhKpsE", c)) {
					copy(1);
				} else {
					return false; // Functions and signatures, which do not occur in the types of nearly all fields
				}
			}
			return text.empty() == false;
		}
	};

	// Whether it is a reference to an object is told by the way the name is put together, as value types can also be this large
	string encoding(const Expansion &name, const string &type) const {
		string text = name.text;
		if (hasSuffix(text, "Xu")) { text.resize(text.size() - 2); }
		if (hasSuffix(text, "Sg")) { text.resize(text.size() - 2); }
		if (text == "yXl") { return "@"; }
		if (name.kind == Class && text.size() == name.end) {
			auto it = classNames.find(name.descriptor);
			return it == classNames.end() ? "@" : "@\"" + it->second + "\"";
		}
		if (name.kind == Class && text.size() > name.end && text[name.end] == 'y' && text.back() == 'G') {
			// Module.Class<Arguments>, and not something else that starts like it
			string generic = hasSuffix(type, "?") ? type.substr(0, type.size() - 1) : type;
			size_t open = generic.find('<');
			int depth = 0;
			for (size_t i = open; i < generic.size(); i++) {
				if (generic[i] == '<') { depth++; }
				if (generic[i] == '>' && generic[i - 1] != '-' && --depth == 0) { return i == generic.size() - 1 ? "@" : ""; }
			}
			return "";
		}
		if (text.compare(0, 2, "So") == 0) {
			size_t p = 2, length = 0;
			while (p < text.size() && isdigit(text[p])) { length = length * 10 + (size_t)(text[p++] - '0'); }
			if (length == 0 || p + length > text.size()) { return ""; }
			string imported = text.substr(p, length), rest = text.substr(p + length);
			if (rest == "C") { return "@\"" + imported + "\""; }
			if (rest == "P_p") { return "@\"<" + imported + ">\""; }
		}
		return "";
	}

public:
	SwiftFields(const AddressSpace &space, const SwiftClassNames &classNames) : space(space), classNames(classNames) {}

	// The stored properties of a class by name
	std::unordered_map<string, SwiftField> read(uint64_t cls) const {
		std::unordered_map<string, SwiftField> rv;
		uint64_t descriptor = space.pointer(cls + 64), fields = descriptor ? relative(descriptor + 16) : 0;
		uint32_t flags = 0, count = 0;
		uint16_t size = 0;
		if (fields == 0 || space.read(descriptor, flags) == false || (flags & 0x1f) != Class) { return rv; }
		if (space.read(fields + 10, size) == false || space.read(fields + 12, count) == false || size < 12 || count > 10000) { return rv; }
		for (uint32_t i = 0; i < count; i++) {
			uint64_t entry = fields + 16 + (uint64_t)i * size;
			uint32_t entryFlags = 0;
			space.read(entry, entryFlags);
			SwiftField field;
			field.isVariable = entryFlags & 2;
			Expansion name{*this};
			if (name.expand(relative(entry + 4), 0)) {
				string mangled = "$s" + name.text + "D", type = demangle(mangled);
				if (type != mangled && type.empty() == false) {
					removeAll(type, "Swift.");
					removeAll(type, "__C.");
					field.type = type;
					field.encoding = encoding(name, type);
				}
			}
			rv[space.string_(relative(entry + 8))] = field;
		}
		return rv;
	}
};
