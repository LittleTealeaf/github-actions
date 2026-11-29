fn main() {
    let sum = sample_crate::add(2, 2);
    assert_eq!(sum, 4);
    println!("sample_bench ok: sum={sum}");
}
