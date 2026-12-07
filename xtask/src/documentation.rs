//! Checks shared declarations, even where private modules limit effective visibility.
//!
//! Syn parses source before cfg evaluation and macro expansion. Shared named fields and shared
//! enum variants are checked. Private contracts and module prose still need human review.
//! Re-exports and trait implementations reuse original contracts. Rustdoc validates compiled docs.

use std::{fs, path::Path};

use syn::{
    Attribute, Expr, Item, Lit, Meta, TraitItem, Type, Visibility,
    visit::{self, Visit},
};

#[derive(Default)]
struct DocumentationVisitor {
    missing: Vec<String>,
    scope: Vec<String>,
    trait_requires_docs: bool,
}

/// Checks product, build-script and xtask declarations for rustdoc without expanding macros.
/// Reports declaration scope paths for missing or empty literal docs, prefixed by the source file.
/// Unreadable or unparseable source is an error. This does not assess whether prose is correct.
pub(super) fn check(root: &Path) -> Result<(), String> {
    let mut paths = Vec::new();
    for entry in fs::read_dir(root.join("crates")).map_err(|error| error.to_string())? {
        let package = entry.map_err(|error| error.to_string())?.path();
        if !package.is_dir()
            || !package
                .join("Cargo.toml")
                .try_exists()
                .map_err(|error| error.to_string())?
        {
            continue;
        }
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
    let mut documentation = DocumentationVisitor::default();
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
            // Only rustdoc can validate documentation supplied by macro expansion.
            Expr::Macro(_) => true,
            _ => false,
        }
    })
}

fn is_shared(visibility: &Visibility) -> bool {
    match visibility {
        Visibility::Public(_) => true,
        Visibility::Restricted(restriction) => !restriction.path.is_ident("self"),
        Visibility::Inherited => false,
    }
}

impl DocumentationVisitor {
    fn require(&mut self, attributes: &[Attribute], name: &syn::Ident) {
        if !has_documentation(attributes) {
            let mut scope = self.scope.clone();
            scope.push(name.to_string());
            self.missing.push(scope.join("::"));
        }
    }
}

impl<'ast> Visit<'ast> for DocumentationVisitor {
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
            && is_shared(visibility)
        {
            self.require(attributes, name);
        }
        visit::visit_item(self, item);
    }

    fn visit_item_struct(&mut self, item: &'ast syn::ItemStruct) {
        self.scope.push(item.ident.to_string());
        for field in &item.fields {
            if let Some(name) = &field.ident
                && is_shared(&field.vis)
            {
                self.require(&field.attrs, name);
            }
        }
        visit::visit_item_struct(self, item);
        self.scope.pop();
    }

    fn visit_item_enum(&mut self, item: &'ast syn::ItemEnum) {
        self.scope.push(item.ident.to_string());
        if is_shared(&item.vis) {
            for variant in &item.variants {
                self.require(&variant.attrs, &variant.ident);
            }
        }
        visit::visit_item_enum(self, item);
        self.scope.pop();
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
        if is_shared(&item.vis) {
            self.require(&item.attrs, &item.sig.ident);
        }
        visit::visit_impl_item_fn(self, item);
    }

    fn visit_impl_item_const(&mut self, item: &'ast syn::ImplItemConst) {
        if is_shared(&item.vis) {
            self.require(&item.attrs, &item.ident);
        }
        visit::visit_impl_item_const(self, item);
    }

    fn visit_impl_item_type(&mut self, item: &'ast syn::ImplItemType) {
        if is_shared(&item.vis) {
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
            && is_shared(visibility)
        {
            self.require(attributes, name);
        }
        visit::visit_foreign_item(self, item);
    }

    fn visit_item_trait(&mut self, item: &'ast syn::ItemTrait) {
        let previous_requirement = self.trait_requires_docs;
        self.trait_requires_docs = is_shared(&item.vis);
        self.scope.push(item.ident.to_string());
        visit::visit_item_trait(self, item);
        self.scope.pop();
        self.trait_requires_docs = previous_requirement;
    }

    fn visit_trait_item(&mut self, item: &'ast TraitItem) {
        if self.trait_requires_docs {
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
    fn unit_shared_documentation_checks_source_visibility_inside_private_modules() {
        let source = r#"
            mod parent { mod child {
                pub fn unrestricted() {}
                pub(crate) fn crate_visible() {}
                pub(super) async fn parent_visible() {}
                pub(in crate::parent) const LIMIT: usize = 1;
                pub(super) struct Record;
                impl Record {
                    pub fn observe(&self) {}
                    pub(super) fn parent_helper(&self) {}
                }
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
                "parent::child::Record::parent_helper",
            ]
        );
    }

    #[test]
    fn unit_shared_documentation_checks_shared_types_values_and_associated_items() {
        let source = r#"
            pub type Alias = usize;
            pub static COUNT: usize = 0;
            pub enum State { Ready }
            pub union Bits { integer: u64 }
            /// A documented record.
            pub struct Record;
            impl Record {
                pub const LIMIT: usize = 1;
                pub type Value = usize;
            }
            unsafe extern "C" { pub fn external_call(); }
        "#;
        assert_eq!(
            missing_documentation(source).unwrap(),
            [
                "Alias",
                "COUNT",
                "State",
                "State::Ready",
                "Bits",
                "Record::LIMIT",
                "Record::Value",
                "external_call",
            ]
        );
    }

    #[test]
    fn unit_shared_documentation_applies_the_same_rules_at_shared_visibilities() {
        for visibility in ["pub", "pub(crate)", "pub(super)", "pub(in crate::parent)"] {
            let source = format!(
                r#"
                    {visibility} fn helper() {{}}
                    {visibility} type Alias = usize;
                    {visibility} const LIMIT: usize = 1;
                    {visibility} static COUNT: usize = 0;
                    {visibility} struct Record {{ {visibility} count: usize }}
                    {visibility} enum State {{ Ready }}
                    {visibility} union Bits {{ integer: u64 }}
                    {visibility} trait Behavior {{
                        fn invoke(&self);
                        const LIMIT: usize;
                        type Value;
                    }}
                    impl Record {{
                        {visibility} fn observe(&self) {{}}
                        {visibility} const LIMIT: usize = 1;
                        {visibility} type Value = usize;
                    }}
                    unsafe extern "C" {{ {visibility} fn external_call(); }}
                "#
            );
            assert_eq!(
                missing_documentation(&source).unwrap(),
                [
                    "helper",
                    "Alias",
                    "LIMIT",
                    "COUNT",
                    "Record",
                    "Record::count",
                    "State",
                    "State::Ready",
                    "Bits",
                    "Behavior",
                    "Behavior::invoke",
                    "Behavior::LIMIT",
                    "Behavior::Value",
                    "Record::observe",
                    "Record::LIMIT",
                    "Record::Value",
                    "external_call",
                ],
                "{visibility}"
            );
        }
    }

    #[test]
    fn unit_member_documentation_distinguishes_members_from_payloads() {
        let source = r#"
            struct Internal {
                pub(super) shared: usize,
                private: usize,
                pub(self) local: usize,
            }
            /// Shared tuple record.
            pub(super) struct Tuple(pub(super) usize);
            enum Local { Undocumented }
            /// Shared state.
            pub(crate) enum State {
                /// The record holds a count.
                Active { count: usize },
                ///
                #[doc(hidden)]
                Empty,
            }
            mod second {
                /// Shared record.
                pub(super) struct Internal {
                    /// Number of pending writes.
                    pub(super) shared: usize,
                    #[cfg(any())]
                    pub(crate) inactive: usize,
                }
            }
        "#;
        assert_eq!(
            missing_documentation(source).unwrap(),
            ["Internal::shared", "State::Empty", "second::Internal::inactive"]
        );
    }

    #[test]
    fn unit_shared_documentation_requires_text_not_ordinary_or_hidden_comments() {
        for comment in ["", "// prose", "///", "#[doc(hidden)]", "#[doc = \"  \" ]"] {
            let source = format!("{comment}\npub fn shared() {{}}");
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
            let source = format!("{comment}\npub fn shared() {{}}");
            assert!(
                missing_documentation(&source).unwrap().is_empty(),
                "{comment}"
            );
        }
    }

    #[test]
    fn unit_shared_documentation_checks_cfg_branches_and_trait_contracts() {
        let source = r#"
            #[cfg(test)] pub fn test_seam() {}
            #[cfg(any())] pub fn disabled_branch() {}
            /// Shared behavior.
            pub trait Behavior {
                fn invoke(&self);
                const LIMIT: usize;
                type Value;
            }
            impl Behavior for Record { fn invoke(&self) {} }
            pub(self) trait LocalBehavior { fn helper(&self); }
            pub(self) type LocalAlias = usize;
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
                "disabled_branch",
                "Behavior::invoke",
                "Behavior::LIMIT",
                "Behavior::Value",
            ]
        );
        assert!(missing_documentation("pub fn incomplete(").is_err());
    }
}
