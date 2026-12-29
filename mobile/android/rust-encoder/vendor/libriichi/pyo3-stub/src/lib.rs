//! No-op stand-ins for pyo3's attribute macros, used when libriichi is built
//! without the `pymod` feature (native consumers such as `native_worker` or
//! the `native_arena` feature).
//!
//! pyo3 0.25 does not expand `#[cfg_attr(feature = "pymod", ...)]` inside
//! proc-macro input, so the pyo3 attributes are written unconditionally in the
//! source. The real macros only exist when pyo3 is an enabled dependency, so
//! non-pymod builds resolve them to these stubs instead: the item is kept
//! verbatim, except that field/variant-level `#[pyo3(...)]` helpers (which
//! only mean something to the real macro) are stripped so no unknown
//! attribute leaks into the expanded output.

use proc_macro::TokenStream;
use quote::quote;

fn strip_pyo3_attrs(item: &mut syn::Item) {
    match item {
        syn::Item::Struct(s) => {
            for field in s.fields.iter_mut() {
                field.attrs.retain(|attr| !attr.path().is_ident("pyo3"));
            }
        }
        syn::Item::Enum(e) => {
            for variant in e.variants.iter_mut() {
                variant.attrs.retain(|attr| !attr.path().is_ident("pyo3"));
                if let syn::Fields::Named(named) = &mut variant.fields {
                    for field in named.named.iter_mut() {
                        field.attrs.retain(|attr| !attr.path().is_ident("pyo3"));
                    }
                }
            }
        }
        _ => {}
    }
}

/// No-op `#[pyclass]`.
#[proc_macro_attribute]
pub fn pyclass(_attr: TokenStream, item: TokenStream) -> TokenStream {
    let mut item = syn::parse_macro_input!(item as syn::Item);
    strip_pyo3_attrs(&mut item);
    quote!(#item).into()
}

/// No-op `#[pyfunction]`.
#[proc_macro_attribute]
pub fn pyfunction(_attr: TokenStream, item: TokenStream) -> TokenStream {
    item
}
