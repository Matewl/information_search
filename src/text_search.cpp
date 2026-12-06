#include "l1/text_search.hpp"
#include "l0/tokenizer.hpp"
#include <chrono>
#include <cmath>
#include <ctime>
#include <queue>
#include <unordered_map>
#include <unordered_set>

namespace l1 {
using namespace l0;
namespace {
using Clock = std::chrono::steady_clock;
double millis(Clock::time_point start) {
    return std::chrono::duration<double, std::milli>(Clock::now() - start).count();
}
bool better(const Hit& a, const Hit& b) {
    return a.score > b.score || (a.score == b.score && a.doc < b.doc);
}
// Linear merge; equal positions cannot satisfy a pair of repeated terms.
uint32_t distance(const std::vector<Span>& a, const std::vector<Span>& b, bool ordered) {
    size_t i = 0, j = 0;
    uint32_t best = END;
    while (i < a.size() && j < b.size()) {
        auto x = a[i].begin, y = b[j].begin;
        if (x < y) { best = std::min(best, y - x); ++i; }
        else if (x > y) { if (!ordered) best = std::min(best, x - y); ++j; }
        else {
            // Keep the left occurrence so a later right occurrence can match it.
            if (!ordered && i + 1 < a.size()) best = std::min(best, a[i + 1].begin - y);
            ++j;
        }
    }
    return best;
}
}
Features positional_features(const std::vector<std::string>& query,
                             const std::vector<std::vector<Span>>& positions) {
    require(query.size() == positions.size(), "query/position size mismatch");
    Features result{};
    if (query.empty()) return result;
    std::unordered_set<std::string> all, found;
    for (size_t i = 0; i < query.size(); ++i) {
        all.insert(query[i]);
        if (!positions[i].empty()) found.insert(query[i]);
    }
    result[1] = double(found.size()) / all.size();
    if (query.size() == 1) return result;
    for (size_t i = 1; i < query.size(); ++i) {
        auto ordered = distance(positions[i - 1], positions[i], true);
        auto unordered = distance(positions[i - 1], positions[i], false);
        if (ordered != END) result[2] += 1.0 / ordered;
        if (unordered != END) result[3] += 1.0 / unordered;
    }
    result[2] /= query.size() - 1;
    result[3] /= query.size() - 1;
    for (auto start : positions.front()) {
        bool matched = true;
        for (size_t i = 1; i < positions.size(); ++i) {
            uint64_t target = uint64_t(start.begin) + i;
            if (target >= END || !std::binary_search(positions[i].begin(), positions[i].end(),
                                                   Span{uint32_t(target), uint32_t(target)})) {
                matched = false;
                break;
            }
        }
        if (matched) { result[4] = 1; break; }
    }
    return result;
}
Result search(const Index& index, std::string_view text, const Options& options) {
    require(index.has_lengths(), "text search requires v3 index; run rebuild-text");
    require(options.candidates > 0 && options.limit <= options.candidates,
            "require 0 <= limit <= candidates and candidates > 0");
    require(std::isfinite(options.k1) && options.k1 > 0 && std::isfinite(options.b) &&
                options.b >= 0 && options.b <= 1, "invalid BM25 parameters");
    for (double w : options.weights) require(std::isfinite(w), "non-finite feature weight");
    require(text.size() <= 65536, "text query exceeds 64 KiB");
    auto start = Clock::now();
    auto cpu_start = std::clock();
    auto query = tokens(text);
    require(query.size() <= 8192, "text query exceeds 8192 tokens");
    Result result;
    if (query.empty() || index.token_count == 0 || options.limit == 0) return result;
    std::vector<std::string> terms;
    std::unordered_map<std::string, size_t> term_ids;
    for (const auto& term : query)
        if (term_ids.emplace(term, terms.size()).second) terms.push_back(term);
    std::vector<double> idf;
    for (const auto& term : terms) {
        uint64_t df = 0;
        for (auto& segment : index.segments) {
            auto t = segment->lookup(term);
            if (t != END) df += get32(segment->terms.at(uint64_t(t) * 40 + 12, 4));
        }
        require(df <= index.documents, "invalid global document frequency");
        idf.push_back(std::log1p((index.documents - df + 0.5) / (df + 0.5)));
    }
    double avgdl = double(index.token_count) / index.documents;
    // The root is the worst retained candidate. Ties always prefer smaller docIDs.
    std::priority_queue<Hit, std::vector<Hit>, decltype(&better)> top(&better);
    for (auto& segment : index.segments) {
        std::vector<Iter> iterators;
        using Entry = std::pair<uint32_t, size_t>;
        std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>> queue;
        for (size_t i = 0; i < terms.size(); ++i) {
            iterators.push_back(segment->iterator(terms[i], &result.stats));
            if (iterators.back()->doc() != END) queue.emplace(iterators.back()->doc(), i);
        }
        while (!queue.empty()) {
            uint32_t doc = queue.top().first;
            double bm25 = 0;
            double norm = options.k1 * (1 - options.b + options.b * index.length(doc) / avgdl);
            do {
                size_t t = queue.top().second;
                queue.pop();
                auto& it = iterators[t];
                double tf = it->frequency();
                bm25 += idf[t] * tf * (options.k1 + 1) / (tf + norm);
                if (it->next() != END) queue.emplace(it->doc(), t);
            } while (!queue.empty() && queue.top().first == doc);
            ++result.matches;
            Hit hit{doc, bm25, {bm25, 0, 0, 0, 0}};
            if (top.size() < options.candidates || better(hit, top.top())) {
                if (!options.exclude_id.empty() && index.document(doc).id == options.exclude_id) continue;
                if (top.size() == options.candidates) top.pop();
                top.push(hit);
            }
        }
    }
    while (!top.empty()) { result.hits.push_back(top.top()); top.pop(); }
    result.candidates = result.hits.size();
    result.retrieval_ms = millis(start);
    start = Clock::now();
    bool need_positions = options.features;
    for (size_t i = 1; i < 5; ++i) need_positions |= options.weights[i] != 0;
    if (need_positions) {
        std::sort(result.hits.begin(), result.hits.end(), [](auto& a, auto& b) { return a.doc < b.doc; });
        size_t cursor = 0;
        for (auto& segment : index.segments) {
            if (cursor == result.hits.size()) break;
            if (result.hits[cursor].doc >= uint64_t(segment->first) + segment->count) continue;
            std::vector<Iter> iterators;
            for (auto& term : terms) iterators.push_back(segment->iterator(term, &result.stats));
            for (; cursor < result.hits.size() &&
                   result.hits[cursor].doc < uint64_t(segment->first) + segment->count; ++cursor) {
                auto& hit = result.hits[cursor];
                std::vector<std::vector<Span>> positions;
                for (auto& term : query) {
                    auto& it = iterators[term_ids.at(term)];
                    if (it->advance(hit.doc) == hit.doc) positions.push_back(it->spans());
                    else positions.emplace_back();
                }
                hit.features = positional_features(query, positions);
                hit.features[0] = hit.score;
            }
        }
    }
    for (auto& hit : result.hits) {
        hit.score = 0;
        for (size_t i = 0; i < 5; ++i) hit.score += options.weights[i] * hit.features[i];
        require(std::isfinite(hit.score), "weighted score overflow");
    }
    std::sort(result.hits.begin(), result.hits.end(), better);
    if (result.hits.size() > options.limit) result.hits.resize(options.limit);
    result.rerank_ms = millis(start);
    result.cpu_ms = 1000.0 * (std::clock() - cpu_start) / CLOCKS_PER_SEC;
    return result;
}
} // namespace l1
