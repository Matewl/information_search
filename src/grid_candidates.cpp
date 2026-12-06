// Separate grid-search scorer. Existing l0/l1_candidates binaries and reported runs are preserved.
// Fixed-candidate evaluation: uses the exact tokenizer, compressed posting iterators
// and positional_features of L1. BM25 collection statistics come from the dev union.
#include "l1/text_search.hpp"
#include "l0/tokenizer.hpp"
#include <chrono>
#include <cmath>
#include <ctime>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <unordered_map>
using namespace l0;
namespace {
double grid_k1 = 1.2, grid_b = 0.75;
std::vector<l1::Hit> score(const Index& index, const std::string& query,
                           std::vector<uint32_t> docs, bool positions) {
    auto sequence = tokens(query);
    require(sequence.size() <= 8192, "query too long");
    std::vector<std::string> terms;
    std::unordered_map<std::string, size_t> ids;
    for (auto& term : sequence)
        if (ids.emplace(term, terms.size()).second) terms.push_back(term);
    std::vector<double> idf;
    for (auto& term : terms) {
        uint64_t df = 0;
        for (auto& segment : index.segments) {
            auto tid = segment->lookup(term);
            if (tid != END) df += get32(segment->terms.at(uint64_t(tid) * 40 + 12, 4));
        }
        idf.push_back(std::log1p((index.documents - df + 0.5) / (df + 0.5)));
    }
    std::sort(docs.begin(), docs.end());
    require(std::adjacent_find(docs.begin(), docs.end()) == docs.end(), "duplicate candidate");
    for (auto doc : docs) require(doc < index.documents, "candidate out of range");
    const double avgdl = index.documents ? double(index.token_count) / index.documents : 0;
    std::vector<l1::Hit> hits;
    size_t cursor = 0;
    for (auto& segment : index.segments) {
        if (cursor == docs.size()) break;
        if (docs[cursor] >= uint64_t(segment->first) + segment->count) continue;
        std::vector<Iter> its;
        for (auto& term : terms) its.push_back(segment->iterator(term, nullptr));
        for (; cursor < docs.size() && docs[cursor] < uint64_t(segment->first) + segment->count; ++cursor) {
            uint32_t doc = docs[cursor];
            double bm25 = 0;
            double norm = avgdl ? grid_k1 * (1 - grid_b + grid_b * index.length(doc) / avgdl) : 0;
            std::vector<std::vector<Span>> unique(terms.size());
            for (size_t t = 0; t < terms.size(); ++t) {
                if (its[t]->advance(doc) == doc) {
                    double tf = its[t]->frequency();
                    bm25 += idf[t] * tf * (grid_k1 + 1) / (tf + norm);
                    if (positions) unique[t] = its[t]->spans();
                }
            }
            l1::Features features{bm25, 0, 0, 0, 0};
            if (positions) {
                std::vector<std::vector<Span>> ordered;
                for (auto& term : sequence) ordered.push_back(unique[ids.at(term)]);
                features = l1::positional_features(sequence, ordered);
                features[0] = bm25;
            }
            hits.push_back({doc, bm25, features});
        }
    }
    require(hits.size() == docs.size(), "missing candidate documents");
    return hits;
}
}
int main(int argc, char** argv) {
    try {
        require(argc >= 3, "usage: l1_grid_candidates INDEX MODEL_WEIGHTS [--features] [--k1 x] [--b x]");
        bool emit_features = false;
        for (int i = 3; i < argc; ++i) {
            std::string option = argv[i];
            if (option == "--features") emit_features = true;
            else {
                require(i + 1 < argc, "missing parameter");
                auto text = std::string(argv[++i]);
                size_t used = 0;
                double value = std::stod(text, &used);
                require(used == text.size() && std::isfinite(value), "invalid finite parameter");
                if (option == "--k1") grid_k1 = value;
                else if (option == "--b") grid_b = value;
                else require(false, "unknown option");
            }
        }
        require(grid_k1 > 0 && grid_b >= 0 && grid_b <= 1, "invalid BM25 parameters");
        bool positions = emit_features;
        Index index(argv[1]);
        require(index.has_lengths(), "v3 index required");
        std::ifstream model(argv[2]);
        l1::Features weights{};
        for (auto& weight : weights) {
            require(bool(model >> weight) && std::isfinite(weight), "invalid five weights");
        }
        std::string extra;
        require(!(model >> extra), "extra model field");
        for (size_t i = 1; i < 5; ++i) positions |= weights[i] != 0;
        std::cout << std::setprecision(17);
        // qid<TAB>query<TAB>comma-separated internal docIDs. Query IDs are opaque;
        // matching numeric query/passage IDs are never removed.
        std::string line;
        while (std::getline(std::cin, line)) {
            auto a = line.find('\t'), b = line.find('\t', a == std::string::npos ? 0 : a + 1);
            require(a != std::string::npos && b != std::string::npos && a > 0, "bad candidate input");
            auto qid = line.substr(0, a);
            require(qid.find_first_not_of("0123456789") == std::string::npos, "numeric dev query IDs required");
            std::vector<uint32_t> docs;
            std::string list = line.substr(b + 1);
            std::replace(list.begin(), list.end(), ',', ' ');
            std::istringstream input(list);
            uint64_t doc;
            while (input >> doc) { require(doc < END, "invalid candidate"); docs.push_back(uint32_t(doc)); }
            require(input.eof() && docs.size() <= 1000, "invalid candidate list");
            auto start = std::chrono::steady_clock::now();
            auto cpu = std::clock();
            auto hits = score(index, line.substr(a + 1, b - a - 1), std::move(docs), positions);
            for (auto& hit : hits) {
                hit.score = 0;
                for (size_t i = 0; i < 5; ++i) hit.score += weights[i] * hit.features[i];
            }
            std::sort(hits.begin(), hits.end(), [](auto& x, auto& y) {
                return x.score > y.score || (x.score == y.score && x.doc < y.doc);
            });
            auto ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
            double cpu_ms = 1000.0 * (std::clock() - cpu) / CLOCKS_PER_SEC;
            std::cout << "{\"query_id\":\"" << qid << "\",\"elapsed_ms\":" << ms << ",\"cpu_ms\":" << cpu_ms << ",\"hits\":[";
            for (size_t i = 0; i < hits.size(); ++i) {
                if (i) std::cout << ',';
                auto& hit = hits[i];
                auto pid = index.document(hit.doc).id;
                require(!pid.empty() && pid.find_first_not_of("0123456789") == std::string::npos, "numeric dev passage IDs required");
                std::cout << "{\"doc_id\":" << hit.doc << ",\"id\":\"" << pid << "\",\"score\":" << hit.score;
                if (emit_features) {
                    std::cout << ",\"features\":[";
                    for (size_t f = 0; f < 5; ++f) { if (f) std::cout << ','; std::cout << hit.features[f]; }
                    std::cout << ']';
                }
                std::cout << '}';
            }
            std::cout << "]}\n";
        }
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
