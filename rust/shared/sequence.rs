//! Ordered matching blocks with Python difflib tie-breaking, for characters and words.
use std::collections::HashMap;
pub(crate) struct Matcher<T = char> {
    pub(crate) a: Vec<T>,
    pub(crate) b: Vec<T>,
    positions: HashMap<T, Vec<usize>>,
}

impl Matcher<char> {
    pub(crate) fn new(first: &str, second: &str, autojunk: bool) -> Self {
        Self::from_parts(first.chars().collect(), second.chars().collect(), autojunk)
    }
}
impl<T: Copy + Eq + std::hash::Hash> Matcher<T> {
    pub(crate) fn from_parts(a: Vec<T>, b: Vec<T>, autojunk: bool) -> Self {
        let mut positions = HashMap::<T, Vec<usize>>::new();
        for (i, item) in b.iter().enumerate() {
            positions.entry(*item).or_default().push(i)
        }
        if autojunk && b.len() >= 200 {
            let cutoff = b.len() / 100 + 1;
            positions.retain(|_, indices| indices.len() <= cutoff);
        }
        Self { a, b, positions }
    }

    pub(crate) fn longest(
        &self,
        lo: usize,
        hi: usize,
        start: usize,
        end: usize,
    ) -> (usize, usize, usize) {
        let mut best = (lo, start, 0);
        let mut prior = HashMap::new();
        for i in lo..hi {
            let mut next = HashMap::new();
            if let Some(indices) = self.positions.get(&self.a[i]) {
                let from = indices.partition_point(|j| *j < start);
                for &j in &indices[from..] {
                    if j >= end {
                        break;
                    }
                    let length = 1 + prior.get(&j).copied().unwrap_or(0);
                    next.insert(j + 1, length);
                    if length > best.2 {
                        best = (i + 1 - length, j + 1 - length, length);
                    }
                }
            }
            prior = next;
        }
        let (mut i, mut j, mut size) = best;
        while i > lo && j > start && self.a[i - 1] == self.b[j - 1] {
            i -= 1;
            j -= 1;
            size += 1;
        }
        while i + size < hi && j + size < end && self.a[i + size] == self.b[j + size] {
            size += 1;
        }
        (i, j, size)
    }

    pub(crate) fn blocks(&self) -> Vec<(usize, usize, usize)> {
        let mut queue = vec![(0, self.a.len(), 0, self.b.len())];
        let mut blocks = Vec::new();
        while let Some((lo, hi, start, end)) = queue.pop() {
            let (i, j, length) = self.longest(lo, hi, start, end);
            if length == 0 {
                continue;
            }
            blocks.push((i, j, length));
            if lo < i && start < j {
                queue.push((lo, i, start, j));
            }
            if i + length < hi && j + length < end {
                queue.push((i + length, hi, j + length, end));
            }
        }
        blocks.sort_unstable();
        let mut merged: Vec<(usize, usize, usize)> = Vec::with_capacity(blocks.len());
        for (i, j, length) in blocks {
            if let Some((a, b, prev)) = merged.last_mut()
                && *a + *prev == i
                && *b + *prev == j
            {
                *prev += length;
            } else {
                merged.push((i, j, length));
            }
        }
        merged
    }
}
