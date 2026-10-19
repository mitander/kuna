//! Presence checks for explicitly shared Rust interfaces, including nested `pub(super)` items.
//!
//! Syn parses maintained source before cfg evaluation and macro expansion. Private helpers are
//! exempt. Fields, variants and module prose remain review judgments. Re-exports and trait
//! implementations reuse their original contracts. Rustdoc checks links and compiler-visible APIs.

use std::{fs, path::Path};

use syn::{
    Attribute, Expr, Item, Lit, Meta, TraitItem, Type, Visibility,
    visit::{self, Visit},
};

#[derive(Default)]
struct SharedDocumentation {
    missing: Vec<String>,
    scope: Vec<String>,
    is_shared_trait: bool,
}

/// Checks product, build-script and xtask declarations for source rustdoc, without expanding it.
/// Returns source-qualified failures for absent/empty literal docs or unreadable/unparseable source.
pub(super) fn check(root: &Path) -> Result<(), String> {
    let mut paths = Vec::new();
    for entry in fs::read_dir(root.join("crates")).map_err(|error| error.to_string())? {
        let package = entry.map_err(|error| error.to_string())?.path();
        collect_source_paths(&package.join("src"), &mut paths)?;
        if package.join("build.rs").is_file() {
            paths.push(package.join("build.rs"));
        }
    }
    collect_source_paths(&root.join("xtask/src"), &mut paths)?;
    paths.sort();

    let mut missing = Vec::new();
    for path in paths {
        let source =
            fs::read_to_string(&path).map_err(|error| format!("{}: {error}", path.display()))?;
        for item in missing_documentation(&source)
            .map_err(|error| format!("{}: {error}", path.display()))?
        {
            missing.push(format!(
                "{}: missing caller rustdoc for {item}",
                path.display()
            ));
        }
    }

    if missing.is_empty() {
        Ok(())
    } else {
        Err(missing.join("\n"))
    }
}

fn collect_source_paths(
    directory: &Path,
    paths: &mut Vec<std::path::PathBuf>,
) -> Result<(), String> {
    for entry in fs::read_dir(directory).map_err(|error| error.to_string())? {
        let entry = entry.map_err(|error| error.to_string())?;
        let path = entry.path();
        if entry
            .file_type()
            .map_err(|error| error.to_string())?
            .is_dir()
        {
            collect_source_paths(&path, paths)?;
        } else if path.extension().is_some_and(|extension| extension == "rs") {
            paths.push(path);
        }
    }
    Ok(())
}

fn missing_documentation(source: &str) -> Result<Vec<String>, syn::Error> {
    let file = syn::parse_file(source)?;
    let mut documentation = SharedDocumentation::default();
    documentation.visit_file(&file);
    Ok(documentation.missing)
}

fn has_documentation(attributes: &[Attribute]) -> bool {
    attributes.iter().any(|attribute| {
        let Meta::NameValue(value) = &attribute.meta else {
            return false;
        };
        if !value.path.is_ident("doc") {
            return false;
        }
        match &value.value {
            Expr::Lit(expression) => {
                matches!(&expression.lit, Lit::Str(text) if !text.value().trim().is_empty())
            }
            // The compiler resolves include_str!/concat! rustdoc. This check does not expand macros.
            Expr::Macro(_) => true,
            _ => false,
        }
    })
}

impl SharedDocumentation {
    fn require(&mut self, attributes: &[Attribute], name: &syn::Ident) {
        if !has_documentation(attributes) {
            let mut scope = self.scope.clone();
            scope.push(name.to_string());
            self.missing.push(scope.join("::"));
        }
    }
}

impl<'ast> Visit<'ast> for SharedDocumentation {
    fn visit_item(&mut self, item: &'ast Item) {
        let declaration = match item {
            Item::Fn(item) => Some((&item.vis, &item.attrs, &item.sig.ident)),
            Item::Const(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Static(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Struct(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Enum(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Union(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Type(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::Trait(item) => Some((&item.vis, &item.attrs, &item.ident)),
            Item::TraitAlias(item) => Some((&item.vis, &item.attrs, &item.ident)),
            _ => None,
        };
        if let Some((visibility, attributes, name)) = declaration
            && !matches!(visibility, Visibility::Inherited)
        {
            self.require(attributes, name);
        }
        visit::visit_item(self, item);
    }

    fn visit_item_mod(&mut self, item: &'ast syn::ItemMod) {
        self.scope.push(item.ident.to_string());
        visit::visit_item_mod(self, item);
        self.scope.pop();
    }

    fn visit_item_impl(&mut self, item: &'ast syn::ItemImpl) {
        let name = match &*item.self_ty {
            Type::Path(path) => path
                .path
                .segments
                .last()
                .map(|segment| segment.ident.to_string()),
            _ => None,
        };
        self.scope.push(name.unwrap_or_else(|| "impl".into()));
        visit::visit_item_impl(self, item);
        self.scope.pop();
    }

    fn visit_impl_item_fn(&mut self, item: &'ast syn::ImplItemFn) {
        if !matches!(item.vis, Visibility::Inherited) {
            self.require(&item.attrs, &item.sig.ident);
        }
        visit::visit_impl_item_fn(self, item);
    }

    fn visit_impl_item_const(&mut self, item: &'ast syn::ImplItemConst) {
        if !matches!(item.vis, Visibility::Inherited) {
            self.require(&item.attrs, &item.ident);
        }
        visit::visit_impl_item_const(self, item);
    }

    fn visit_impl_item_type(&mut self, item: &'ast syn::ImplItemType) {
        if !matches!(item.vis, Visibility::Inherited) {
            self.require(&item.attrs, &item.ident);
        }
        visit::visit_impl_item_type(self, item);
    }

    fn visit_foreign_item(&mut self, item: &'ast syn::ForeignItem) {
        let declaration = match item {
            syn::ForeignItem::Fn(item) => Some((&item.vis, &item.attrs, &item.sig.ident)),
            syn::ForeignItem::Static(item) => Some((&item.vis, &item.attrs, &item.ident)),
            syn::ForeignItem::Type(item) => Some((&item.vis, &item.attrs, &item.ident)),
            _ => None,
        };
        if let Some((visibility, attributes, name)) = declaration
            && !matches!(visibility, Visibility::Inherited)
        {
            self.require(attributes, name);
        }
        visit::visit_foreign_item(self, item);
    }

    fn visit_item_trait(&mut self, item: &'ast syn::ItemTrait) {
        let was_shared_trait = self.is_shared_trait;
        self.is_shared_trait = !matches!(item.vis, Visibility::Inherited);
        self.scope.push(item.ident.to_string());
        visit::visit_item_trait(self, item);
        self.scope.pop();
        self.is_shared_trait = was_shared_trait;
    }

    fn visit_trait_item(&mut self, item: &'ast TraitItem) {
        if self.is_shared_trait {
            match item {
                TraitItem::Fn(item) => self.require(&item.attrs, &item.sig.ident),
                TraitItem::Const(item) => self.require(&item.attrs, &item.ident),
                TraitItem::Type(item) => self.require(&item.attrs, &item.ident),
                _ => {}
            }
        }
        visit::visit_trait_item(self, item);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_shared_documentation_checks_every_explicit_visibility() {
        let source = r#"
            mod parent { mod child {
                pub fn unrestricted() {}
                pub(crate) fn crate_visible() {}
                pub(super) async fn parent_visible() {}
                pub(in crate::parent) const LIMIT: usize = 1;
                pub(super) struct Record;
                impl Record { pub(super) fn observe(&self) {} }
            }}
            fn root_private_helper() {}
        "#;
        assert_eq!(
            missing_documentation(source).unwrap(),
            [
                "parent::child::unrestricted",
                "parent::child::crate_visible",
                "parent::child::parent_visible",
                "parent::child::LIMIT",
                "parent::child::Record",
                "parent::child::Record::observe",
            ]
        );
    }

    #[test]
    fn unit_shared_documentation_checks_shared_types_values_and_associated_items() {
        let source = r#"
            pub(self) type LocalAlias = usize;
            pub(crate) static COUNT: usize = 0;
            pub(super) enum State { Ready }
            pub union Bits { integer: u64 }
            /// A documented record does not impose comments on every obvious field.
            pub struct Record { pub count: usize }
            impl Record { pub(super) const LIMIT: usize = 1; }
            unsafe extern "C" { pub fn external_call(); }
        "#;
        assert_eq!(
            missing_documentation(source).unwrap(),
            [
                "LocalAlias",
                "COUNT",
                "State",
                "Bits",
                "Record::LIMIT",
                "external_call",
            ]
        );
    }

    #[test]
    fn unit_shared_documentation_requires_text_not_ordinary_or_hidden_comments() {
        for comment in ["", "// prose", "///", "#[doc(hidden)]", "#[doc = \"  \" ]"] {
            let source = format!("{comment}\npub(super) fn shared() {{}}");
            assert_eq!(
                missing_documentation(&source).unwrap(),
                ["shared"],
                "{comment}"
            );
        }
        for comment in [
            "/// Caller contract.",
            "/** Caller contract. */",
            "#[doc = \"Caller contract.\"]",
            "#[doc = include_str!(\"contract.md\")]",
        ] {
            let source = format!("{comment}\npub(super) fn shared() {{}}");
            assert!(
                missing_documentation(&source).unwrap().is_empty(),
                "{comment}"
            );
        }
    }

    #[test]
    fn unit_shared_documentation_checks_cfg_branches_and_trait_contracts() {
        let source = r#"
            #[cfg(test)] pub(super) fn test_seam() {}
            /// Shared behavior.
            pub(super) trait Behavior {
                fn invoke(&self);
                const LIMIT: usize;
                type Value;
            }
            impl Behavior for Record { fn invoke(&self) {} }
            struct Record;
            impl Record { fn private_helper(&self) {} }
            pub use other::Documented;
            // pub fn inside_comment() {}
            const TEXT: &str = "pub fn inside_string() {}";
        "#;
        assert_eq!(
            missing_documentation(source).unwrap(),
            [
                "test_seam",
                "Behavior::invoke",
                "Behavior::LIMIT",
                "Behavior::Value",
            ]
        );
        assert!(missing_documentation("pub fn incomplete(").is_err());
    }
}
