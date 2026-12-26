// What Swift frameworks in a shared cache export, as tab-separated lines for swift-interface.py:
//
//	S <module> <symbol> <use> <requirements>
//	T <module> <kind> <type> <superclass> <generic parameters> <requirements> <fields> <size>,<flags>
//	A <module> <type> <protocol> <associated types>
//
// Types are written as mangled names. <use> tells how a function treats the pointer that it may get to self, or to an indirect result
// if it is an initializer or a static getter: M stores through it, I uses it, D finishes without having looked at it, U is a function
// that only reports that it is unavailable on the platform, and - means that it cannot be told.

class SwiftExports {
	const SharedCache &cache;
	const AddressSpace &space;
	std::unordered_set<uint64_t> unavailableReporters;
	using Symbols = std::map<string, uint64_t>; // Without the _$s that starts them

	enum ContextKind : uint32_t { Module = 0, Extension = 1, Anonymous = 2, Protocol = 3, Class = 16, Struct = 17, Enum = 18 };
	static constexpr int selfRegister = 20, resultRegister = 8;

	// Relative pointers
	uint64_t relative(uint64_t address) const {
		int32_t offset;
		return space.read(address, offset) && offset ? address + (int64_t)offset : 0;
	}

	uint64_t indirectable(uint64_t address) const {
		int32_t offset;
		if (space.read(address, offset) == false || offset == 0) { return 0; }
		uint64_t target = address + (int64_t)(offset & ~1);
		return (offset & 1) ? space.pointer(target) : target;
	}

	// The mangled name of a type or protocol from its descriptor
	string contextName(uint64_t descriptor, int depth = 0) const {
		uint32_t flags;
		if (descriptor == 0 || depth > 12 || space.read(descriptor, flags) == false) { return ""; }
		uint32_t kind = flags & 0x1f;
		auto identifier = [](const string &name) { return std::to_string(name.size()) + name; };
		if (kind == Module) {
			string name = space.string_(relative(descriptor + 8));
			return name == "Swift" ? "s" : name == "__C" || name == "__ObjC" ? "So" : identifier(name);
		}
		if (kind == Extension || kind == Anonymous) { return contextName(indirectable(descriptor + 4), depth + 1); }
		const char *suffix = kind == Class ? "C" : kind == Struct ? "V" : kind == Enum ? "O" : kind == Protocol ? "P" : nullptr;
		string name = space.string_(relative(descriptor + 8)), parent = contextName(indirectable(descriptor + 4), depth + 1);
		return suffix == nullptr || name.empty() || parent.empty() ? "" : parent + identifier(name) + suffix;
	}

	// A mangled name with its symbolic references written out, or ? if it has one that cannot be
	string typeName(uint64_t address) const {
		string name;
		for (int i = 0; address && i < 4096; i++) {
			uint8_t c;
			if (space.read(address, c) == false) { return "?"; }
			if (c == 0) { return name.empty() ? "?" : name; }
			if (c == 1 || c == 2) {
				uint64_t target = relative(address + 1);
				if (c == 2) { target = space.pointer(target); }
				uint32_t flags;
				string context = space.read(target, flags) ? contextName(target) : "";
				if (context.empty()) { return "?"; }
				if ((flags & 0x1f) == Protocol) { context.pop_back(); }
				name += context;
				address += 5;
			} else if (c < 0x20) {
				return "?";
			} else {
				name += (char)c;
				address++;
			}
		}
		return "?";
	}

	string protocolName(uint64_t address) const {
		int32_t offset;
		if (space.read(address, offset) == false || (offset & 2)) { return "?"; } // Objective-C protocols
		uint64_t target = address + (int64_t)(offset & ~3);
		string name = contextName((offset & 1) ? space.pointer(target) : target);
		return name.empty() ? "?" : name;
	}

	// <subject>~<kind>~<protocol or type>|...
	string requirements(uint64_t header, int *parameterCount = nullptr) const {
		uint16_t counts[4];
		if (space.read(header, counts) == false) { return ""; }
		if (parameterCount) { *parameterCount = counts[0]; }
		string result;
		for (int i = 0; i < counts[1]; i++) {
			uint64_t entry = header + sizeof(counts) + ((counts[0] + 3) & ~3) + 12 * i;
			uint32_t flags = 0;
			space.read(entry, flags);
			uint32_t kind = flags & 0x1f;
			if (kind == 5) { continue; } // ~Copyable and ~Escapable
			string other = kind == 0 ? protocolName(entry + 8) : kind == 1 || kind == 2 ? typeName(relative(entry + 8)) : "?";
			result += (result.empty() ? "" : "|") + typeName(relative(entry + 4)) + "~" + std::to_string(kind) + "~" + other;
		}
		return result;
	}

	// Where a stub goes: adrp + add, or adrp + (add) + ldr
	uint64_t stubTarget(uint64_t address) const {
		uint32_t i[4];
		if (space.read(address, i) == false) { return 0; }
		int k = i[0] == 0xd503245f ? 1 : 0; // bti c
		if ((i[k] & 0x9f000000) != 0x90000000) { return 0; }
		int64_t pages = (((int64_t)((i[k] >> 5) & 0x7ffff) << 2) | ((i[k] >> 29) & 3)) << 43 >> 43;
		uint64_t page = ((address + 4 * k) & ~0xfffull) + (pages << 12), offset = (i[k + 1] >> 10) & 0xfff;
		if ((i[k + 1] & 0xffc00000) == 0xf9400000) { return space.pointer(page + (offset << 3)); }
		if ((i[k + 1] & 0xffc00000) != 0x91000000) { return 0; }
		bool loads = (i[k + 2] & 0xffc00000) == 0xf9400000 && ((i[k + 2] >> 5) & 31) == (i[k + 1] & 31);
		return loads ? space.pointer(page + offset + (((i[k + 2] >> 10) & 0xfff) << 3)) : page + offset;
	}

	// Whether a function starts by reporting that it is unavailable
	bool isUnavailable(uint64_t address, int depth = 0) const {
		for (int n = 0; n < 24; n++) {
			uint32_t i;
			if (space.read(address + 4 * n, i) == false || i == 0xd65f03c0 || i == 0xd65f0fff) { return false; }
			if ((i & 0x7c000000) != 0x14000000) { continue; }
			uint64_t target = address + 4 * n + (int64_t)((int32_t)(i << 6) >> 6) * 4;
			uint64_t stub = target;
			for (int hop = 0; hop < 4 && stub; hop++, stub = stubTarget(stub)) {
				if (unavailableReporters.count(stub)) { return true; }
			}
			if (depth < 2 && isUnavailable(target, depth + 1)) { return true; }
			if ((i & 0x80000000) == 0) { return false; } // b
		}
		return false;
	}

	char use(uint64_t address, int reg) const {
		uint32_t aliases = 1u << reg;
		bool used = false, branched = false;
		auto verdict = [&](char other) { return used ? 'I' : other; };
		auto holds = [&](int r) { return r < 31 && (aliases >> r & 1); };
		auto overwrite = [&](int r) { if (r < 31) { aliases &= ~(1u << r); } };

		for (int n = 0; n < 400; n++) {
			uint32_t i;
			if (space.read(address + 4 * n, i) == false) { break; }
			int rd = i & 31, rn = (i >> 5) & 31, rm = (i >> 16) & 31, rt2 = (i >> 10) & 31;
			if (i == 0xd65f03c0 || i == 0xd65f0fff) { return verdict(branched ? '-' : 'D'); } // ret
			if ((i & 0xfc000000) == 0x14000000 || (i & 0xfe1f0000) == 0xd61f0000 || (i & 0xffe0001f) == 0xd4200000) { return verdict('-'); } // b, br, brk
			if ((i & 0xfc000000) == 0x94000000 || (i & 0xfe000000) == 0xd6000000) { // Calls preserve x19 to x28
				if (reg == resultRegister) { return verdict('-'); }
				aliases &= 0xfff80000;
			} else if ((i & 0x7e000000) == 0x34000000 || (i & 0x7e000000) == 0x36000000 || (i & 0xff000000) == 0x54000000) { // Conditional branches
				branched = true;
				continue;
			} else if ((i & 0x1f000000) == 0x10000000 || (i & 0x1f800000) == 0x12800000) { // adr, adrp, mov immediate
				overwrite(rd);
			} else if ((i & 0x3b000000) == 0x18000000) { // ldr literal
				if ((i & (1 << 26)) == 0) { overwrite(rd); }
			} else if ((i & 0x0a000000) == 0x08000000) { // Other loads and stores
				bool vector = i & (1 << 26), pair = (i & 0x3a000000) == 0x28000000, load = pair ? (i >> 22) & 1 : ((i >> 22) & 3) != 0;
				if (holds(rn)) {
					if (load == false) { return 'M'; }
					used = true;
				}
				if (load && vector == false) {
					overwrite(rd);
					if (pair) { overwrite(rt2); }
				}
			} else if ((i & 0x1c000000) == 0x10000000) { // Data processing, immediate
				bool from = holds(rn);
				if (from) { used = true; }
				if ((i & 0x1f000000) == 0x11000000 && (i >> 29 & 1) && rd == 31) { continue; } // cmp
				if (from && (i & 0x7f800000) == 0x11000000) { aliases |= rd < 31 ? 1u << rd : 0; } else { overwrite(rd); }
			} else if ((i & 0x0e000000) == 0x0a000000) { // Data processing, register
				bool move = (i & 0xffe0ffe0) == 0xaa0003e0;
				bool from = holds(rm);
				if (from || (move == false && holds(rn))) { used = true; }
				if (move && from) { aliases |= rd < 31 ? 1u << rd : 0; } else { overwrite(rd); }
			}
			if (aliases == 0) { return verdict(branched ? '-' : 'D'); }
		}
		return verdict('-');
	}

	void writeSymbols(FILE *out, const Image &image, const Symbols &exports) const {
		auto text = image.sections.find("__text");
		for (auto &[symbol, address] : exports) {
			bool isFunction = false;
			if (text != image.sections.end()) {
				for (auto &section : text->second) { isFunction |= address >= section.addr && address < section.addr + section.size; }
			}
			char treatment = '-';
			if (isFunction) {
				treatment = isUnavailable(address) ? 'U' : use(address, hasSuffix(symbol, "fC") || hasSuffix(symbol, "vgZ") ? resultRegister : selfRegister);
			}
			bool isOpaqueType = hasSuffix(symbol, "QOMQ");
			fprintf(out, "S\t%s\t$s%s\t%c\t%s\n", image.importName.c_str(), symbol.c_str(), treatment, isOpaqueType ? requirements(address + 8).c_str() : "");
		}
	}

	// <name>~<var, let or indirect>~<type>|...
	string fields(uint64_t descriptor) const {
		uint16_t entrySize;
		uint32_t count;
		string result;
		if (descriptor == 0 || space.read(descriptor + 10, entrySize) == false || space.read(descriptor + 12, count) == false) { return ""; }
		for (uint32_t i = 0; i < count && i < 3000; i++) {
			uint64_t entry = descriptor + 16 + (uint64_t)i * entrySize, type = relative(entry + 4);
			uint32_t flags = 0;
			space.read(entry, flags);
			result += (result.empty() ? "" : "|") + space.string_(relative(entry + 8)) + (flags & 1 ? "~indirect~" : flags & 2 ? "~var~" : "~let~") + (type ? typeName(type) : "");
		}
		return result;
	}

	void writeTypes(FILE *out, const Image &image, const Symbols &exports) const {
		for (const char *name : {"__swift5_types", "__swift5_types2"}) {
			auto found = image.sections.find(name);
			if (found == image.sections.end()) { continue; }
			for (auto &section : found->second) {
				for (uint64_t entry = section.addr; entry + 4 <= section.addr + section.size; entry += 4) {
					int32_t offset;
					if (space.read(entry, offset) == false) { break; }
					uint64_t descriptor = entry + (offset & ~3);
					if (offset & 3) { descriptor = space.pointer(descriptor); }
					uint32_t flags;
					if (space.read(descriptor, flags) == false) { continue; }
					uint32_t kind = flags & 0x1f;
					if (kind < Class || kind > Enum) { continue; }
					string type = contextName(descriptor);
					if (type.empty() || exports.count(type + "Mn") == 0) { continue; }

					uint64_t superclass = kind == Class ? relative(descriptor + 20) : 0;
					int parameters = 0;
					string generic = flags & 0x80 ? requirements(descriptor + (kind == Class ? 44 : 28) + 8, &parameters) : "";
					string size;
					auto metadata = exports.find(type + "N");
					if (kind != Class && metadata != exports.end()) {
						uint64_t witnesses = space.pointer(metadata->second - 8), bytes = 0;
						uint32_t layout = 0;
						if (witnesses && space.read(witnesses + 64, bytes) && space.read(witnesses + 80, layout)) { size = std::to_string(bytes) + "," + std::to_string(layout); }
					}
					fprintf(out, "T\t%s\t%s\t%s\t%s\t%d\t%s\t%s\t%s\n", image.importName.c_str(), kind == Class ? "class" : kind == Struct ? "struct" : "enum", type.c_str(),
						superclass ? typeName(superclass).c_str() : "", parameters, generic.c_str(), fields(relative(descriptor + 16)).c_str(), size.c_str());
				}
			}
		}
	}

	void writeAssociatedTypes(FILE *out, const Image &image) const {
		auto found = image.sections.find("__swift5_assocty");
		if (found == image.sections.end()) { return; }
		for (auto &section : found->second) {
			for (uint64_t entry = section.addr; entry + 16 <= section.addr + section.size;) {
				uint32_t count, size;
				if (space.read(entry + 8, count) == false || space.read(entry + 12, size) == false || size == 0) { break; }
				string types;
				for (uint32_t i = 0; i < count; i++) {
					uint64_t record = entry + 16 + (uint64_t)i * size;
					types += (types.empty() ? "" : "|") + space.string_(relative(record)) + "~" + typeName(relative(record + 4));
				}
				fprintf(out, "A\t%s\t%s\t%s\t%s\n", image.importName.c_str(), typeName(relative(entry)).c_str(), typeName(relative(entry + 4)).c_str(), types.c_str());
				entry += 16 + (uint64_t)count * size;
			}
		}
	}

public:
	explicit SwiftExports(const SharedCache &cache) : cache(cache), space(cache.space) {
		auto core = cache.imagesByPath.find("/usr/lib/swift/libswiftCore.dylib");
		if (core == cache.imagesByPath.end()) { return; }
		for (auto &[symbol, address] : core->second->exports("_$s")) {
			if (symbol.find("diagnoseUnavailableCodeReached") != string::npos) { unavailableReporters.insert(address); }
		}
	}

	bool write(FILE *out, const string &path) const {
		auto found = cache.imagesByPath.find(path);
		if (found == cache.imagesByPath.end()) { return false; }
		const Image &image = *found->second;
		auto symbols = image.exports("_$s");
		Symbols exports(symbols.begin(), symbols.end());
		writeSymbols(out, image, exports);
		writeTypes(out, image, exports);
		writeAssociatedTypes(out, image);
		return true;
	}
};
